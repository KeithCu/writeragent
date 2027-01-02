# Chat and script editor fuzzing

This is the fuzzer for the parts of WriterAgent where most things happen at the same time: the chat sidebar, the queue that carries its work onto LibreOffice's main thread, and the window for Python scripts and cells. It lets a pretend person click, type, stop and close in thousands of different orders, and checks that nothing gets lost, mixed up or stuck.

As in [compute fuzzing](compute-fuzzing.md), the bugs are in the *when*: Stop that lands between two tool calls, a second document that asks something meanwhile, a script that opens while the last one is still being saved. The same scheduler picks the order of all threads, and a seed brings it back.

| Part | What it does |
|---|---|
| [Main thread queue](../../tests/framework/test_main_thread_orders.py) | Workers put work onto LibreOffice's main thread while sends are stopped, time out or end |
| [Chat](../../tests/chatbot/test_chat_orders.py) | One or two documents chat; the person sends, stops, clears and answers approval cards, and other programs use the tools |
| [Chat modes](../../tests/chatbot/test_chat_mode_orders.py) | Web Research, Edit Selection, messages from other documents, voice, pictures, `/compact`, and closing in the middle of it all |
| [Voice](../../tests/chatbot/test_chat_mode_orders.py) ([`test_voice_orders.py`](../../tests/chatbot/test_voice_orders.py) holds the planted faults) | Record by click, by holding or hands-free, in between typing, sending, Stop and Clear, while replies are read aloud |
| [Compaction](../../tests/chatbot/test_compaction_orders.py) | Long chats that get summarized, on their own or with `/compact`, while the person stops, clears or uses a second document |
| [Chat failures](../../tests/chatbot/test_chat_failure_orders.py) | The same chats while saving the history, a tool, a tool call or the model goes wrong |
| [Script editor](../../tests/scripting/test_editor_orders.py) | The person types, saves, runs, switches, creates, deletes, closes and opens something else |

## How it works

### Real and pretend

| Part | Real | Pretend |
|---|---|---|
| Queue | `queue_executor.py` and `send_cancellation.py` | LibreOffice's callback service, the workers |
| Chat | the sidebar's Send, Stop and Clear code, the tool loop, streaming, the queue, the approval step | the model, the document, three tools, the buttons and text boxes, settings, the recorder |
| Voice | the recorder's state, the hold and hands-free gestures, the sentence queue of the speech | the recorder's process, transcription, the programs that make and play speech |
| Compaction | the code that cuts, summarizes and sends again | the model, which writes a summary by copying the names it finds |
| Script editor | LibreOffice's side, the Python of the window process, the page's JavaScript (in node), the script store | the pipes, the window itself, the text box in it, settings, running a script |

All of them use the scheduler of the compute fuzzer, so every lock, wait and sleep is a place where another thread can go on, and time is pretend. A share of the orders also switches threads in the middle of ordinary code, or lets a time limit run out early.

**LibreOffice's event loop** is one thread that takes clicks and callbacks, one at a time, in a chosen order. A dialog or a long tool starts a loop inside the loop, as in LibreOffice. That's where many bugs come from: a click is handled in the middle of something else.

**LibreOffice is often busy.** In the editor orders the main loop sleeps now and then for up to 1.5 seconds. With a quick LibreOffice most messages arrive before the person can do the next thing, and little goes wrong.

**The person is human.** They need a moment to get from one window to the other. Without that limit, most failures are ones nobody could cause.

### What is checked

- **It ends.** Each answer, save and run is over within a set time, the buttons read right, and nothing is left behind: no thread, queue item, session, lock or "Saving...".
- **The chat's text** is what the model sent, once and in order, on the screen and in the history. The history is one that a model accepts.
- **Stop means stop**, and only for the chat where it was clicked.
- **Every spoken word** ends up in one place, a question or the Ask box, and the microphone is on only when the sidebar says so.
- **Speech ends** with Stop, Clear, Send, Record and closing.
- **A summary loses nothing.** Each name from the chat is still in the request, as itself or in the summary, and nothing from before Clear is.
- **A script** is only stored under the name the window showed with that text.
- **Typed text** only goes away when it's stored somewhere, or when the person said so.
- **The window and LibreOffice agree** on what is open and whether it has unsaved edits.
- **No exception** reaches LibreOffice, a thread's end or the page.

Whether the checks can be trusted is tested as well: `planted(...)` puts a mistake into the Python code, `replacements` puts one into the page's JavaScript, and the test passes only when the fuzzer notices.

## Running it

| To run | Command |
|---|---|
| Queue and chat, for as long as you like | `make chat-fuzz` (8 hours), `MINUTES=15`, `JOBS=2` |
| One failure from it again | `make chat-fuzz REPLAY=build/chat-fuzz/…` |
| One chat part with more seeds | `WRITERAGENT_CHAT_ORDERS=5000 python -m pytest --timeout=0 tests/chatbot/test_chat_orders.py` |
| One seed of a chat part | `WRITERAGENT_CHAT_SEED=17 python -m pytest …` |
| Compaction with more seeds | `WRITERAGENT_CHAT_ORDERS=5000 python -m pytest --timeout=0 tests/chatbot/test_compaction_orders.py` |
| One compaction seed | `WRITERAGENT_CHAT_SEED=17 python -m pytest tests/chatbot/test_compaction_orders.py` |
| Voice orders with more seeds | `WRITERAGENT_CHAT_ORDERS=5000 python -m pytest --timeout=0 -k voice tests/chatbot/test_chat_mode_orders.py` ([`voice_sim.py`](../../tests/harness/voice_sim.py) runs the recording scenarios) |
| One voice seed | `WRITERAGENT_CHAT_SEED=17 python -m pytest -k voice tests/chatbot/test_chat_mode_orders.py` |
| The editor with more seeds | `WRITERAGENT_EDITOR_ORDERS=200 python -m pytest --timeout=0 tests/scripting/test_editor_orders.py` |
| One editor seed | `WRITERAGENT_EDITOR_SEED=17 python -m pytest …` |

Use `.venv/bin/python`.

The editor orders still have known failures. The seeds known to fail are listed with reasons in [`test_editor_orders.py`](../../tests/scripting/test_editor_orders.py) and left out of the default runs; a named seed still runs one. A larger count finds more. The voice orders leave out a few seeds too, with reasons in [`voice_sim.py`](../../tests/harness/voice_sim.py).

`make chat-fuzz` takes turns between the main-thread, chat, chat-mode (including `voice_rec_*`), compaction, chat-failure, sub-agent, ACP agent backend (`acp_*`), MCP-server, MCP-client, and (on Linux) MCP-tunnel orders. For the scheduler-based scenarios, one order in four runs with line switching and one in ten also uses `early_jump=0.03`; `sub_agent`, `acp_*`, `mcp_server`, `mcp_client`, and `tunnel` do not use those two options. Failures are saved under `build/chat-fuzz/`. The MCP and tunnel orders use real sockets or processes, so a replay may need several tries, and one pass does not prove a fix. Chat assertions that quote a product error, such as Edit Selection `errored unexpectedly` or an image send that `produced neither an answer`, stay separate kinds so two different crashes are both saved. The editor orders are a separate pytest run: about 1 order in 100 still fails, `chat-fuzz` takes new seeds, and one failure makes the nightly run red.

Pull requests run a short share of each part. The [nightly workflow](../../.github/workflows/nightly-uno.yml) runs `make chat-fuzz MINUTES=15` with new seeds.

## What was run

On December 27, 2026, with a throwaway version of these tests and trial fixes for what it found:

| Run | Size |
|---|---|
| The queue alone | about 11,000 orders |
| Chat, all modes | more than 23,000 orders |
| Voice | about 12,000 orders |
| Compaction | about 5,000 orders with more than 40,000 requests |
| Script editor | about 8,500 orders, nearly two thirds with a busy LibreOffice |

The queue and the chat ended without a failure. In the editor 39 orders still failed. Not all were traced. Those that were turned out to be false alarms or things listed under "Known limits".

What it found shows what it's good for:

- **Stop in the wrong document.** With two documents open, Stop in one could end the other one's answer, or let an edit of its own through.
- **Something that never ends.** Edit Selection stayed busy for good after Stop in another document's chat.
- **An edit that came back undone.** After Run, switching to another script and back showed the text from before the edit.
- **Lost typing.** Opening another cell while LibreOffice was busy replaced unsaved text without a question.
- **The wrong name in a question.** "Save changes?" named the script that was opened first, not the one with the changes.
- **A recording that blocked the sidebar.** Clear, right after the end of a recording, left the chat busy for good.

Many failures were false alarms: the check was too strict, or the pretend person did what nobody could. Each one took a trace to find out, so it pays to print what the person did, what the page called and what was stored, with the time.

## What isn't covered

- **The two ends of the chat.** [Model stream and sidebar fuzzing](stream-and-sidebar-fuzzing.md) covers the real model connection and the real sidebar.
- **A real document.** Edits are noted, not made. [Document fuzzing](document-fuzzing.md) does the opposite.
- **The real script window.** pywebview and the text editor in it are pretend. The script window has no such run.
- **The init script and LaTeX windows.** They share the code of the cell window, but no order opens them.

### Known limits

These take a lot of bad luck, so they were left alone:

- Text typed in the split second in which LibreOffice opens another script is lost.
- Text typed after Save is lost without a question when LibreOffice opens another script before the window has seen that Save's answer.
- When two scripts are opened quickly while LibreOffice is busy, and the first question is answered Save and the second Don't save, the window can end on the first script instead of the second.
- Save right after Delete, while LibreOffice is busy, brings the script back, and the window shows another one.
- Close, while a save and the next opening are both waiting, can leave a window that no longer belongs to LibreOffice.
- When a cell is saved twice while LibreOffice is busy and only the second save fails, the window says there are no unsaved edits until the next one.
- The question about unsaved changes can name a script the window no longer shows.
- After a refused Save of a built-in helper, that question can name the earlier script.

In the chat:

- With two documents, a reply that is read aloud in one is heard by the open microphone of the other.
- Stop while a refused recording is being transcribed drops the words.
- A question or tool result that is larger than the model's window fails when it is sent. The next question shortens it and goes on, unless compaction is off or the size of the window is unknown; then the error stays until Clear.

## Ideas for later

### Open

- `[eng S few]` Give the init script and LaTeX windows a share of the editor orders.
- `[eng S few]` Number the replies to a cell's Save, as for scripts, so that the first reply can't count for a second save that fails.
- `[eng M few]` Chat and editor in one run on one queue: the chat edits a document while a script runs on it.
- `[eng M few]` Run other background work the same way, for example the grammar checker's.
- `[eng S few]` Let the editor's runner cut a failure down to the steps that matter. Traces of 14 to 25 steps take a while to read.
- `[eng S few]` Compaction and voice in one order. Each runs with the other one off.
- `[eng S few]` Leave notices like "[No text from model]" out of what is read aloud.

## Extending it

**Something new to click.** Add it to the pretend person with a weight, and say in a check what must hold afterwards. If it can replace text, say when that is fine.

**A new message between LibreOffice and the editor.** Nothing to do when both sides are real code. Only the page's calls to Python are listed by name in [`editor_page.js`](../../tests/harness/editor_page.js).

**A failure.** Replay the seed and read the trace from the end. First ask whether a person could do that, then whether the check is right, then look at the code.

How to put other code on the scheduler is in [compute fuzzing](compute-fuzzing.md#extending-it).
