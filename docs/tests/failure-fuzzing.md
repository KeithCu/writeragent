# Process and network failure fuzzing

What happens when something WriterAgent depends on dies, hangs, or answers nonsense in the middle of a call? These fuzzers break one thing after another, in random orders, and check that the user still gets a result or a clear message, that nothing runs twice, and that the next call works again.

The dependencies themselves are not under test. Each one is replaced by a small pretend version that misbehaves on demand. All the WriterAgent code around it is real.

Related: [compute service fuzzing](compute-fuzzing.md) explains the scheduler, the seeds and `planted(...)`, which are used here too. [OCR fuzzing](ocr-fuzzing.md) kills and stalls the OCR process. [The mock sidebar tests](mock-llm-sidebar.md) try single failures in a real LibreOffice.

## What is broken, and what stays real

| Area | Real | Pretend | Test file |
|---|---|---|---|
| Python child | the worker manager, the pipes, the child process | nothing; the test kills the child | [`tests/scripting/test_killed_child_orders.py`](../../tests/scripting/test_killed_child_orders.py) |
| Harper | `HarperRuntime`, its pipes, restarts | a small harper-ls | [`tests/writer/locale/test_harper_orders.py`](../../tests/writer/locale/test_harper_orders.py) |
| MCP server | the HTTP server, the protocol, the document gates, the main-thread queue | two documents and five tools; rude clients on raw sockets | [`tests/mcp_server/test_mcp_server_orders.py`](../../tests/mcp_server/test_mcp_server_orders.py) |
| MCP tunnel | the tunnel manager, the MCP HTTP server, applying settings, starting and ending programs | one small program that stands in for cloudflared, bore, ngrok and tailscale, opens no connection, and hangs, dies or prints nonsense | [`tests/mcp_server/test_tunnel_orders.py`](../../tests/mcp_server/test_tunnel_orders.py) |
| MCP client | the connection, sessions, circuit breaker | a server that drops, hangs, restarts and forgets | [`tests/mcp_client/test_mcp_client_orders.py`](../../tests/mcp_client/test_mcp_client_orders.py) |
| Reading aloud | `tts_service`, the Kokoro worker, the endpoint code | one pretend engine behind Kokoro, Piper, the players and the system voices, and a small endpoint server | [`tests/audio/test_read_aloud_orders.py`](../../tests/audio/test_read_aloud_orders.py) |
| Speech input | the recorder process, the Whisper script, the voice downloads | a microphone, faster-whisper, a download server | [`tests/audio/test_speech_input_orders.py`](../../tests/audio/test_speech_input_orders.py) |
| Model requests | `LlmClient`, retries, pacing, sockets | a busy server that drops connections | [`tests/framework/client/test_busy_server_orders.py`](../../tests/framework/client/test_busy_server_orders.py) |
| Chat | Send, Stop, the tool loop, the drain | a history database that stops taking writes, tools that fail, odd tool calls | [`tests/chatbot/test_chat_failure_orders.py`](../../tests/chatbot/test_chat_failure_orders.py) |
| Sub-agents | `run_smol_side_turn` in the five sidebar modes that use it | the model and three tools | [`tests/chatbot/test_sub_agent_orders.py`](../../tests/chatbot/test_sub_agent_orders.py) |
| Agent backends | the sidebar's Send, Stop, Clear and close, `ACPBackend`, `ACPConnection` with its threads | the outside agent (Hermes, Claude Code and so on), its process and pipes, the permission box | [`tests/acp/test_acp_orders.py`](../../tests/acp/test_acp_orders.py) |
| OCR | `run_vision`, the worker manager, the pipes, our HTML export (real `css-inline` and `latex2mathml`) | a small Docling package driven by JSON plans in picture bytes | [`tests/vision/test_ocr_orders.py`](../../tests/vision/test_ocr_orders.py) |

200 random Docling-shaped HTML pages also go through `prepare_html_for_lo_import` in [`tests/vision/venv/test_vision_html_export_random_pages.py`](../../tests/vision/venv/test_vision_html_export_random_pages.py). See [OCR fuzzing](ocr-fuzzing.md).

One more part, the MCP port taken by another program while the server starts, stops and moves, was run once with a throwaway script.

What several MCP agents and a typing user do to each other needs real documents. That has [a part of its own](#mcp-agents-and-a-user-in-real-libreoffice).

## How it works

**A seed decides everything that can be decided**: who calls, when, what breaks, and when Stop is pressed. The chat and ACP parts run on the scheduler with pretend time, so a seed brings the same order back exactly. The sub-agent turns need neither, since Stop comes at a counted call, so their seeds repeat exactly too. The others use real processes and real sockets. There a seed repeats the plan but not the exact moment, so a rare failure may need a few tries.

**Limits are made short.** A wait of 30 seconds becomes 1 or 2, so an order takes seconds.

**One pretend speech engine.** Kokoro, Piper and faster-whisper are Python packages, so a venv with a few pretend modules is enough to run our real worker scripts. The players and system voices are small programs on the `PATH`. They all ask one module what to do in this run: work, be slow, hang, raise, crash, exit, print junk, or write nothing, an empty file or half a file. The endpoint is a small server with faults of its own, such as 401, 429 or a cut reply. The "sound" is a text file with the names of the sentences, so the log of the players shows what was heard, in which order, and when it stopped. See [speech engine orders](speech-engine-orders.md).

**One pretend tunnel program.** The same small script is put on the `PATH` under the four names. A plan tells each start what to do: be slow, print nothing, half a line, junk, or a second address, exit at once or later, refuse the token, or ignore being ended. It writes down when it started, which port it got and what it printed. So the test can compare the address the user is shown with the programs that really run. Meanwhile the tunnel and the server are switched on and off, and provider and port change.

**The pretend agent** for the agent backends runs on the scheduler too, with its pipes, so its seeds repeat exactly. It is slow, silent, crashes, cuts a line in two, sends junk, asks for permission at a bad moment, or goes on after Stop. Meanwhile the person stops, clears, sends the next message at once, changes the backend, the model or the document's address, or closes the sidebar. Every answer holds the name of its question, so text in the wrong place is easy to find. In some orders the permission box stays open longer than the silence limit.

## Running it

Except in the speech and OCR tests, a failed seed prints the command that repeats it. The sub-agent and agent backend orders use the chat variables (`WRITERAGENT_CHAT_ORDERS`, `WRITERAGENT_CHAT_SEED`); `make chat-fuzz` includes sub-agent, agent backend (`acp_*`), MCP server, MCP client, and (on Linux) MCP tunnel. The speech and OCR tests have fixed seeds and no variable; a failure names the seed or case, and usually the folder with its logs. See [speech engine orders](speech-engine-orders.md). The random orders of the Python child, Harper and the busy server run at night; the others run in every pull request.

| To run | Command |
|---|---|
| Busy server with more seeds | `WRITERAGENT_BUSY_ORDERS=100 python -m pytest --timeout=0 tests/framework/client/test_busy_server_orders.py` |
| One busy-server seed | `WRITERAGENT_BUSY_SEED=17 python -m pytest tests/framework/client/test_busy_server_orders.py` |
| Killed Python child with more seeds | `WRITERAGENT_KILLED_CHILD_ORDERS=200 python -m pytest --timeout=0 tests/scripting/test_killed_child_orders.py` |
| One killed-child seed | `WRITERAGENT_KILLED_CHILD_SEED=17 python -m pytest tests/scripting/test_killed_child_orders.py` |
| MCP tunnel with more seeds | `WRITERAGENT_TUNNEL_ORDERS=200 python -m pytest --timeout=0 tests/mcp_server/test_tunnel_orders.py` |
| One tunnel seed | `WRITERAGENT_TUNNEL_SEED=17 python -m pytest tests/mcp_server/test_tunnel_orders.py` |
| MCP server or client with more seeds | `WRITERAGENT_MCP_ORDERS=200 python -m pytest --timeout=0 tests/mcp_server/test_mcp_server_orders.py tests/mcp_client/test_mcp_client_orders.py` |
| One MCP seed | `WRITERAGENT_MCP_SEED=17 python -m pytest tests/mcp_server/test_mcp_server_orders.py tests/mcp_client/test_mcp_client_orders.py` |
| Harper with more seeds | `WRITERAGENT_HARPER_ORDERS=200 python -m pytest --timeout=0 tests/writer/locale/test_harper_orders.py` |
| One Harper seed | `WRITERAGENT_HARPER_SEED=17 python -m pytest tests/writer/locale/test_harper_orders.py` |

Use `.venv/bin/python`.

## What is checked

- **Nothing runs twice.** Each script and each tool call counts its runs outside the process that may die. An outside tool can send a mail, so a repeated call matters more than a lost one.
- **The outcome is honest.** "OK" means it ran once and the answer is its own. If a tool may have run but its answer was lost, the error must say so. "Busy" means it didn't run.
- **There is always an end**: a result, or an error with a message, within a set time.
- **Nothing is allowed without the user.** An agent gets "allow" only after a Yes in the box for that very request.
- **Stop works** within a fraction of a second, also in a retry wait or a stalled reply.
- **It recovers.** When the failures end, the next call works, without a visit to Settings.
- **Nothing is left over**: no process, temp file, lock or request.
- **The user is told** when something was left out or replaced.

`planted(...)` puts mistakes into the code to see that the checks notice them. That paid off here. The first version of the Python child test missed a planted mistake completely: a new child takes two seconds to start, and nearly every kill hit that start, where nothing can go wrong. Now the killer mostly waits until a script has begun.

## MCP agents and a user in real LibreOffice

One to three real Writer and Calc documents are open. Two or three agents edit them at once over HTTP, naming a document by its id, by its file address, or not at all. `xdotool` is the user: it types, changes windows, undoes, saves, opens dialogs and closes documents. Everything runs outside LibreOffice, so a crash or a freeze is seen from there too.

Each agent's edit and each word of the user has a name that occurs nowhere else. At the end of a session:

- each edit is in its document once and in no other one, and only if its answer said ok;
- the user's words are whole and where they were typed: the first Writer paragraph is the user's line, and Calc dumps name each non-empty cell (`Sheet1.A3:…`) and each chart (`CHART:name`);
- each Undo step takes back the work of one author, and after the last step the document is as it was at the start;
- LibreOffice was never busy for more than three seconds, and the server still answers.

The dump includes LibreOffice's start-up window and leaves out hidden documents, such as the Writer that Calc `insert_html` keeps for the last paste. Undo and Redo in a document switch off the strict checks for that document only. One session in four leaves Undo and Redo out, so those checks still run.

### Every tool while the user types

A smaller check found the most. `make mcp-typing-check` runs the MCP tools, one call at a time, in each of these ways, and the user types on every time:

- **`cursor`:** the user is in the middle of a word in the document the tool works on.
- **`selection`:** a word is selected there, and the user types over it.
- **`cells`:** a block of cells is selected there (Calc only).
- **`background`:** the user is in the middle of a word in the front document, and the tool works on one behind it.

First each call runs alone, in a document that already holds the user's word. The saved flat ODF file of that document is the answer key: after the same call with the user typing around it, the file must be the same, so the word is whole and the edit is there once. A few Writer tools insert at the user's cursor; there the new object may be before or behind the word. In the last way the user's own document must also be as if no tool had run. "The user is typing" (`USER_IS_TYPING`) is a proper answer when nothing changed.

The calls are in [`scripts/mcp_typing_check_cases.py`](../../scripts/mcp_typing_check_cases.py), for Writer, Calc, Draw and Impress. A tool that MCP lists and the table doesn't know fails the check, so a new tool needs a line there, or a reason to leave it out. Bugs of LibreOffice itself are listed as `KNOWN`; they are printed and don't fail the check.

Linux only and run by hand: it isn't part of `make test`, pull requests or the nightly run. It needs the same programs as `make sidebar-fuzz`.

```bash
make mcp-typing-check                        # all four apps at once, about 11 minutes
make mcp-typing-check APP=calc               # one app
make mcp-typing-check APP=draw TOOL=slide_add,slide_move MODE=cursor
```

Screenshots of failed calls are in `build/mcp-typing-check/<app>/`. A call that is wrong in the same way with and without a typing user isn't noticed here; that is what the tests of the tool are for.

What usually breaks the user's typing, for whoever writes a new tool:

- A `.uno:` command works in the view, so it can end the cell entry or the text edit. The UNO call for the same step often doesn't.
- Going to another page or sheet and back ends it too, and so does selecting a cell, even in a spreadsheet in the background.
- A view cursor that is saved with `getStart()` comes back without the user's selection.

### Running the live sessions

Linux only, not part of `make test`, pull requests or the nightly run. It needs the same programs as `make sidebar-fuzz`, and it keeps its own HOME and profile under `build/mcp-live-fuzz/`.

```bash
make mcp-live-fuzz                   # 5 minutes, random seed
make mcp-live-fuzz MINUTES=2 SEED=42 # 2 minutes starting at seed 42
make mcp-live-fuzz REPLAY=42         # replay seed 42 ten times and report failure count
```

Failed sessions are saved under `build/mcp-live-fuzz/` as JSON plus a screenshot.

## What was run

On December 28, 2026, with the rough versions:

| Part | Size |
|---|---|
| Python child | 56 orders with 231 kills |
| Harper | 300 orders, and one bad sentence in LibreOffice 26.8 |
| MCP server | 500 orders, 13,600 requests |
| MCP tunnel | about 1,000 orders |
| MCP agents and a user in LibreOffice 26.8 | about 190 sessions, 20,000 calls |
| MCP client | 192 orders |
| Reading aloud | 280 orders of 2 to 4 replies |
| Speech input | 120 tries each of Whisper, the endpoint, recording and downloads |
| Model requests | 260 orders |
| MCP port taken | 218 orders |
| Chat with a failing history | 360 orders |
| Chat with failing tools and odd calls | 750 orders |
| Sub-agents | 1,600 turns |
| Agent backends | 25,000 orders, most of them with trial fixes, and 44 with a real process and real pipes |

The Python child, the MCP server, the retries, the recorder and the port handling held up. So did the tunnel: no program was left running after a switch, a quit or a crash. Some of what the rest found, as a record of what this is good for:

- After an outside MCP server lost its answer, the model read a plain failure and could do the same thing again.
- One sentence that crashed harper-ls came back forever, and the ones behind it were never checked.
- A download that broke off counted as whole, so a picture lost its lower part.
- A history that couldn't be written broke the chat in the middle of a turn.
- After Clear, an outside agent still knew the cleared chat.
- A permission box left open for ten minutes ended the turn, and the Yes did nothing.
- An agent that failed halfway took the text it had already written with it.

The MCP rounds found, among others:

- Rich text that an agent put into a cell ended what the user was typing in another one, and the rest overwrote it.
- An agent's Undo moved the user's cursor, and could take back the user's words instead of its own edit.
- A tunnel that had given up, or a taken port, was only named in a dialog nobody opens.

Most false alarms came from the pretend side: a Stop that wasn't wired up as the app does it, a reply marked as replaced when none followed, a model that streamed text and then reported none, a user who typed into a cell of an agent.

## What isn't covered

- **Windows and macOS.** Their voices, players and way of killing processes are only covered by unit tests. The speech tests run on Linux only. The tunnel test runs on Linux only. The Python child and Harper tests also run on macOS, but not on Windows.
- **The phonemizer install.** Kokoro installs Misaki with pip for some languages. A pip that hangs or fails wasn't tried.
- **The engines themselves**, and how they sound.
- **Transcription through an endpoint.** Only the rough version tried it with failures.
- **Real tunnel services.** Their programs are only played, from their documented output.
- **Real agents.** Whether Hermes or Claude Code keep to the protocol isn't checked, nor how they start on Windows and macOS.
- **An agent's edits with the failure orders.** They come through the MCP server, which has its own orders. Those orders still use pretend documents.
- **Several MCP agents at once on slides and drawings**, and MCP agents with Track Changes on. `make mcp-typing-check` runs one tool at a time.
- **Failures in a real LibreOffice.** Only the Harper case and the MCP tunnel were tried there. [MCP agents with a typing user](#mcp-agents-and-a-user-in-real-libreoffice) is a separate live run. A later run also killed harper-ls and the Python child in a real LibreOffice ([LibrePy and LibreHarper](librepy-libreharper-fuzzing.md)).

## Ideas for later

### Open

- `[eng M few]` Let the pretend agent edit through the real MCP server during its turn, and press Stop in the middle. An agent that ignores Stop has up to 3 seconds before it is killed.
- `[feature S few]` Tell the user when an agent was replaced after a crash, or got a new session because the document was saved under a new name. It no longer knows the chat above.
- `[eng S few]` When the MCP port is taken as LibreOffice starts, the server stays off and no message appears. Try again a little later, or show a message.
- `[eng S few]` Let the live MCP sessions edit Impress and Draw documents too.
- `[eng S few]` Run the live MCP sessions with Track Changes on.
- `[eng S few]` After about 30 seconds without a network the tunnel gives up for good. Try again now and then, or when the network is back.
- `[eng S few]` Look at where the keyboard focus goes when a new document opens beside a sidebar chat. After two chats it was sometimes in the chat's text, so typing went nowhere.
- `[eng M few]` Combine failures: the network drops while a sub-agent runs and the chat is being compacted.
- `[eng M few]` Put the MCP client and the model requests on the scheduler with a pretend socket. Then a seed repeats exactly, and thousands of orders fit into a minute.
- `[eng S few]` Kill the embeddings child too. It is a second worker with the same manager. OCR was tried this way.
