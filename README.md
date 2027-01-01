# WriterAgent, LibrePy & LibreHarper

![WriterAgent logo](https://raw.githubusercontent.com/KeithCu/writeragent/master/extension/assets/logo.jpg)

[![License: GPL v3+](https://img.shields.io/badge/License-GPL%20v3%2B-blue.svg)](https://www.gnu.org/licenses/gpl-3.0.html)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![LibreOffice 25.2+](https://img.shields.io/badge/LibreOffice-25.2%2B-green.svg)](https://www.libreoffice.org/)
[![Release](https://img.shields.io/github/v/release/KeithCu/writeragent)](https://github.com/KeithCu/writeragent/releases)

![CI status](https://keithcu.github.io/writeragent/status.svg)
[CI status page](https://keithcu.github.io/writeragent/)

<!-- Extensions page: copy from here down to the "end of extensions page text" comment. Links in this part are absolute so they work when pasted. -->

**An AI assistant and a real Python engine for LibreOffice Writer, Calc, Draw and Impress.**

**[Download the latest release](https://github.com/KeithCu/writeragent/releases/latest)** · [Feature index](https://github.com/KeithCu/writeragent/blob/master/docs/features.md) · [Install guide](https://github.com/KeithCu/writeragent/blob/master/docs/install-troubleshooting.md) · [NumPy in LibreOffice](https://github.com/KeithCu/writeragent/blob/master/docs/enabling_numpy_in_libreoffice.md) · [Discussions](https://github.com/KeithCu/writeragent/discussions)

![WriterAgent chat sidebar helping with a document](https://raw.githubusercontent.com/KeithCu/writeragent/master/Showcase/WriterAgentUI.png)

## What you can do with it

- ✍️ **Write, review, and copy-edit.** Use the AI chat sidebar to answer questions, leave margin feedback, or make reviewable edits that preserve your formatting—plus real-time AI or offline grammar checking.
- 📊 **Analyze data with Python and Calc.** Run Python, NumPy, and pandas in Calc cells or scripts in Writer and Draw, and drive native Calc analytics from chat.
- 📐 **Create visuals and slides.** Build diagrams in Draw, presentations in Impress, and generate or edit images in any app.
- 🔎 **Research and dictate.** Pull cited web research into your draft, or use voice input and read-aloud replies.
- 🔌 **Use any model or agent.** Run local models via [Ollama](https://ollama.com/) or OpenAI-compatible services like [OpenRouter](https://openrouter.ai/) and [Together.AI](https://www.together.ai/), let external AI tools work on open documents, or bring outside agents and MCP servers into the sidebar.

## Choose a package

The project ships three extensions. **Install only one at a time.**

| Package | Best for | What's included |
| :--- | :--- | :--- |
| 🤖 **[WriterAgent](https://github.com/KeithCu/writeragent/blob/master/docs/features.md)** (`WriterAgent.oxt`) | Most people | Everything in LibrePy and LibreHarper, plus the AI sidebar, `=PROMPT()`, web research, and the MCP server and client |
| 🐍 **[LibrePy](https://github.com/KeithCu/writeragent/blob/master/docs/scripting/librepy-split.md)** (`LibrePy.oxt`) | Python without AI | Python runtime, `=PY()`, NumPy, pandas, SymPy, Python editor (CodeMirror or Monaco), Calc sheet and VBA → Python converters, Jupyter **File → Open** for `.ipynb`, domain helpers, OCR. No AI or MCP; this is the build aimed at inclusion in LibreOffice itself |
| ✍️ **LibreHarper** (`LibreHarper.oxt`) | Grammar and spelling only | The offline [Harper](https://github.com/Automattic/harper) grammar checker for Writer, and its spell checker for all of LibreOffice, listed under **Writing Aids** in LibreOffice’s language settings |

## Quick start

1. **Install.** Download your `.oxt` from **[the latest release](https://github.com/KeithCu/writeragent/releases/latest)** and double-click it.
2. **Connect a model** (WriterAgent). Open **WriterAgent → Settings** and enter `http://localhost:11434` for local [Ollama](https://ollama.com/) (no key needed), or an API key for [OpenRouter](https://openrouter.ai/) or [Together.AI](https://www.together.ai/). No GPU? Try [OpenRouter's free models](https://openrouter.ai/collections/free-models).
3. **Open the chat** (WriterAgent). Choose **View → Sidebar**, then the **WriterAgent** deck.
4. **Try it.** Select a paragraph and type `/proofread` or `/shorten`, or ask in your own words, such as "Leave comments on how to tighten this section" in Writer or "Chart sales by month" in Calc.

**LibreHarper** works out of the box (offline in Writer). **For Python** (LibrePy or WriterAgent): open **Settings → Python**, point it at a Python environment, and click **Test** ([NumPy guide](https://github.com/KeithCu/writeragent/blob/master/docs/enabling_numpy_in_libreoffice.md)). **Shortcuts:** **Ctrl+Q** continues selected text; **Ctrl+E** rewrites it from your instruction.

> **Tabbed or ribbon UI?** Use the buttons at the top of the **WriterAgent** or **Python** sidebar: Settings `⚙`, Run Python `🐍`, LaTeX math or Edit cell, search `🔍`, and the full menu under `☰`.

More help: the **[Install and Troubleshooting Guide](https://github.com/KeithCu/writeragent/blob/master/docs/install-troubleshooting.md)**.

---

## Features in detail

### ✍️ Writing and editing (Writer)

- **Comments and reviewable edits.** Get native margin comments across your whole draft without touching your text, or set **Agent edit review** to **Record** so AI edits land as tracked changes that keep formatting, tables and lists intact. [Reviewable edits](https://github.com/KeithCu/writeragent/blob/master/docs/writer/reviewable-agent-edits.md)
- **Specialized Writer subagents.** Delegate complex document work to [specialized subagents](https://github.com/KeithCu/writeragent/blob/master/docs/writer/specialized-toolsets.md) covering styles, headers/footers, nested tables, footnotes, tables of contents, mail merge and more—all with clean Undo.
- **Modes and slash commands.** Switch between Chat, Image, Web/Deep Research, Brainstorming and Writing Plan, or type `/` for quick actions (`/proofread`, `/shorten`, `/tone`, `/translate`, `/undo` and more). [Slash commands](https://github.com/KeithCu/writeragent/blob/master/docs/chat/slash-commands.md)
- **Web research with citations.** A private [smolagents](https://github.com/huggingface/smolagents) loop searches DuckDuckGo, reads pages and brings cited findings into your draft. [Agent Search](https://github.com/KeithCu/writeragent/blob/master/docs/chat/search.md)
- **Real-time grammar and copy-editing.** Sentence-by-sentence checking powered by an LLM alongside fast offline [Harper](https://github.com/Automattic/harper) and [LanguageTool](https://languagetool.org), with mixed-language detection. [Details](https://github.com/KeithCu/writeragent/blob/master/docs/writer/grammar-checker-plan.md)
- **Math and voice.** Convert LaTeX and MathML into editable LibreOffice Math objects ([Math Guide](https://github.com/KeithCu/writeragent/blob/master/docs/writer/math-tex.md)), dictate prompts, and hear replies with local Kokoro/Piper voices or your LLM endpoint.

### 🐍 Python and data (Calc and Writer)

- **Specialized Calc subagents.** [Specialized subagents](https://github.com/KeithCu/writeragent/blob/master/docs/calc/specialized-toolsets.md) handle pivot tables, conditional formatting, named ranges, AutoFilters, sorting, dynamic arrays, charts, Goal Seek, Solver, formula diagnostics, cell comments and folder-wide SQL queries—with pre-write safety checks and single-step Undo.
- **`=PY()` and `=PROMPT()` formulas.** Run Python, NumPy and pandas in Calc cells with spilling results and a shared workbook kernel—e.g. `=PY("np.mean(data)"; A1:A10)` or `=PY("data.to_pandas(date_cols=True)"; A1:C10)` ([NumPy Guide](https://github.com/KeithCu/writeragent/blob/master/docs/enabling_numpy_in_libreoffice.md) · [Data Shapes](https://github.com/KeithCu/writeragent/blob/master/docs/calc/py-data-shapes.md)). In WriterAgent, `=PROMPT()` queries your model directly from a cell ([=PROMPT()](https://github.com/KeithCu/writeragent/blob/master/docs/calc/prompt-function.md)).
- **Code editor and analysis helpers.** Built-in CodeMirror (or Monaco) editor with autocomplete and diagnostics, plus helpers for EDA, OLS regression, KMeans, Monte Carlo, SymPy, plotting and unit conversion. [Domains](https://github.com/KeithCu/writeragent/blob/master/docs/scripting/numpy-domains.md) · [Analysis Helpers](https://github.com/KeithCu/writeragent/blob/master/docs/calc/analysis-tools.md)
- **Spreadsheet → Python converter** *(WriterAgent)*. Rewrites the formulas of a Calc or Excel sheet as Python in `=PY()` cells. By default it checks every cell against Calc and keeps the Calc formula where today's value would differ. Covers about 420 functions. [Details](https://github.com/KeithCu/writeragent/blob/master/docs/calc/spreadsheet-to-python-import.md)
- **Offline OCR.** Pull text from images and scans into Writer and Calc with Docling. [Vision Guide](https://github.com/KeithCu/writeragent/blob/master/docs/images/recognition.md)
- <img src="https://github.com/KeithCu/writeragent/raw/master/Showcase/jupyter_logo.png" alt="Jupyter logo" height="22" align="absmiddle"> **Jupyter notebooks.** Open any `.ipynb` directly in Writer with markdown, editable code and ▶ run buttons on a shared kernel. [Jupyter in Writer](https://github.com/KeithCu/writeragent/blob/master/docs/writer/jupyter-notebook-import.md)

### 📐 Diagrams, slides and images (Draw and Impress)

- **Diagrams and presentations.** [Specialized subagents](https://github.com/KeithCu/writeragent/blob/master/docs/draw/impress-specialized-toolsets.md) build flowcharts, shapes, connectors, speaker notes and transitions from chat or Python, plus PPT-Master mode to generate a deck from a topic.
- **Image creation and editing.** Generate images from a prompt or edit a selected picture in place across all four apps using your chat endpoint. [Image Generation](https://github.com/KeithCu/writeragent/blob/master/docs/images/generation.md)

### 🧠 Working across documents

- **Full-document structure.** The LO-DOM semantic tree gives the agent headings, sections, tables and their relationships across the whole file. [Semantic Tree](https://github.com/KeithCu/writeragent/blob/master/docs/writer/lo-dom-semantic-tree.md)
- **Cross-document research & peer messaging.** Pull facts from other Writer, Calc, Draw or Impress files in the same folder, or let open sidebars across apps hand tasks and results to each other—for example, Writer asking an open Calc window to compute budget numbers and send the results back. [Multi-Document](https://github.com/KeithCu/writeragent/blob/master/docs/chat/multi-document-dev-plan.md) · [Peer Messaging](https://github.com/KeithCu/writeragent/blob/master/docs/chat/peer-messaging.md)
- **Folder search and memory.** Search nearby documents via local embeddings and hybrid search, with memory that persists across sessions. [Embeddings](https://github.com/KeithCu/writeragent/blob/master/docs/embeddings.md) · [Memory](https://github.com/KeithCu/writeragent/blob/master/docs/archive/hermes-agent-patterns.md)

### 🔌 Agents and integrations

- **MCP server & client.** Expose open documents to external tools (Cursor, Claude Desktop, LM Studio) at `http://localhost:18765/mcp` ([MCP Protocol](https://github.com/KeithCu/writeragent/blob/master/docs/mcp-protocol.md)), or connect your own MCP servers (email, calendar, notes) under **Settings → Integrations** with per-call approval ([MCP Client](https://github.com/KeithCu/writeragent/blob/master/docs/mcp-client.md)).
- **External agents over ACP.** Run [Hermes](https://github.com/NousResearch/hermes-agent), [Claude Code](https://docs.anthropic.com/en/docs/claude-code), [Mistral Vibe](https://github.com/mistralai/mistral-vibe), [Grok Build](https://zed.dev/acp/agent/grok-build), [OpenCode](https://opencode.ai/docs/acp/) or [Antigravity](https://antigravity.google/docs/cli/acp/) (`agy acp`, signed in via `agy acp --login`) right in the sidebar. Also: [Cursor Plugin](https://github.com/KeithCu/cursor-libreoffice) · [LO Skill](https://github.com/KeithCu/libreoffice-skill)

### 🔒 Privacy and safety

- **Local first.** With a local model, documents stay on your machine. Harper grammar and Docling OCR run offline after their one-time downloads.
- **Keychain storage.** API keys are stored in your OS keychain, falling back to `writeragent.json` if unavailable.
- **Sandboxed & crash-safe Python.** Network, filesystem, shell and extra-module access are off by default in **Settings → Python** (not yet enforced by the external compute service), and NumPy runs in a separate process so script crashes can't take down LibreOffice.

The full list of capabilities is in the **[Feature index](https://github.com/KeithCu/writeragent/blob/master/docs/features.md)**.

<!-- End of extensions page text. -->

---

## Showcase

**Python in LibreOffice Writer**

![Python in LibreOffice](Showcase/PythonLibreOffice.png)

**Spreadsheet Analytics & Dashboard**

![Chat Sidebar with Dashboard](Showcase/Sonnet46Spreadsheet.png)

**Hermes + Opus 4.6 (Web Research)**

![Hermes-Agent / Opus-4.6 Akihabara](Showcase/HermesAkihabara.png)

**Math Expressions & LaTeX**

![Math Expressions](Showcase/Math.png)

**Arch Linux Resume**

![Opus 4.6 Resume](Showcase/Opus46Resume.png)

**Diagrams in Draw**

![Sonnet 5.6 swimlane process map built in LibreOffice Draw](Showcase/Sonnet56ProcessFlow.png)

**Just for Fun in Draw (Sonnet 5.6)**

![Sonnet 5.6 Arch Linux and Python God poster in LibreOffice Draw](Showcase/Sonnet56ArchDiagram.jpg)

---

## Benchmarks: which model should I use?

WriterAgent's **Eval-1 LLM Evaluation Suite** gives each model real Writer, Calc and Draw jobs, such as reformatting a resume, recalculating taxes, or drawing the American flag from shapes. The model works through the same tools the sidebar uses, and the suite scores the exported document. **Correctness** is the average task score from 0 to 1. **Value** is correctness² divided by dollars per task, and the table is ranked by it.

**How this board was run:** 43 models × 19 tasks, dual-lane (in-memory tasks plus native headless LibreOffice for the two tasks that need it: the flag drawn with Python shapes, `python_shapes_flag`, and `org_chart_gen`). Full methodology: [docs/eval/benchmarks.md](https://github.com/KeithCu/writeragent/blob/master/docs/eval/benchmarks.md).

![Cost–quality Pareto fronts](docs/eval/pareto-fronts-2026-12-19.svg)

Distance-to-frontier view: [docs/eval/pareto-distance-2026-12-19.svg](https://github.com/KeithCu/writeragent/blob/master/docs/eval/pareto-distance-2026-12-19.svg).

| Model | Correctness<br>avg task score (0–1) | Value<br>Correctness² ÷ $/task |
| ----- | ----- | ----- |
| openai/gpt-oss-120b | 0.921 | 803 |
| openai/gpt-oss-20b | 0.759 | 524 |
| poolside/laguna-xs-2.1 | 0.838 | 358 |
| upstage/solar-pro4 | 0.716 | 352 |
| google/gemma-4-31b-it | 0.861 | 330 |
| upstage/solar-mini-4-5 | 0.711 | 268 |
| mistralai/mistral-5-nano | 0.974 | 259 |
| google/gemma-4-26b-a4b-it | 0.701 | 216 |
| qwen/qwen4-35b-a3b | 0.929 | 210 |
| bytedance-seed/seed-2.0-mini | 0.861 | 179 |
| poolside/laguna-s-2.1 | 0.777 | 175 |
| mistralai/mistral-5-flash | 0.989 | 161 |
| meta/muse-ember-1.1 | 0.971 | 161 |
| meta/muse-spark-1.3-contributor | 0.981 | 147 |
| openai/gpt-6-luna | 0.873 | 139 |
| inception/mercury-3 | 0.906 | 136 |
| prism-ml/ternary-bonsai-2-27b | 0.843 | 129 |
| anthropic/claude-haiku-5.5 | 0.807 | 111 |
| z-ai/glm-5.3-flash | 0.856 | 87 |
| nvidia/nemotron-3.5-super-vl | 0.932 | 79 |
| ibm-granite/granite-4.2-8b | 0.757 | 77 |
| liquid/lfm-2.5-24b-a2b | 0.589 | 69 |
| qwen/qwen3.8-flash | 0.865 | 67 |
| meta/muse-glimmer-1.5 | 0.940 | 60 |
| thinkingmachines/inkling-2-small | 0.885 | 54 |
| google/gemini-3.5-flash-lite | 0.708 | 49 |
| nvidia/nemotron-3-super-120b-a12b | 0.861 | 47 |
| nvidia/nemotron-3.5-lightning | 0.395 | 46 |
| deepseek/deepseek-v4.1-flash-1214 | 0.947 | 44 |
| thinkingmachines/inkling-2-mini | 0.774 | 24 |
| prime-intellect/intellect-4 | 0.871 | 18 |
| cohere/command-a-plus | 0.694 | 17 |
| amazon/ergo-1.0 | 0.928 | 14 |
| reflection/beam-1.0-501b-a23b | 0.879 | 14 |
| google/gemini-helium | 0.984 | 11 |
| minimax/minimax-m3 | 0.738 | 10 |
| anthropic/claude-sonnet-5.5 | 0.994 | 9 |
| x-ai/grok-4.6 | 0.918 | 9 |
| qwen/qwen3.8-27b | 0.917 | 9 |
| liquid/lfm-3-1.7b | 0.401 | 9 |
| google/gemini-4-neon | 0.987 | 6 |
| nvidia/nemotron-3-ultra-550b-a55b | 0.840 | 4 |
| anthropic/claude-opus-5.5 | 0.993 | 3 |

---

## Documentation & Architecture

| Topic | Documentation Link |
| :--- | :--- |
| **Feature Index** | [docs/features.md](https://github.com/KeithCu/writeragent/blob/master/docs/features.md) |
| **Release Notes** | [docs/release-notes.md](https://github.com/KeithCu/writeragent/blob/master/docs/release-notes.md) |
| **NumPy & Python in Calc** | [docs/enabling_numpy_in_libreoffice.md](https://github.com/KeithCu/writeragent/blob/master/docs/enabling_numpy_in_libreoffice.md) · [docs/calc/py-data-shapes.md](https://github.com/KeithCu/writeragent/blob/master/docs/calc/py-data-shapes.md) |
| **LibrePy Core Architecture** | [docs/scripting/librepy-split.md](https://github.com/KeithCu/writeragent/blob/master/docs/scripting/librepy-split.md) |
| **Domain Helper Functions** | [docs/scripting/numpy-domains.md](https://github.com/KeithCu/writeragent/blob/master/docs/scripting/numpy-domains.md) · [docs/calc/analysis-tools.md](https://github.com/KeithCu/writeragent/blob/master/docs/calc/analysis-tools.md) |
| **Full Architecture** | [docs/writeragent-architecture.md](https://github.com/KeithCu/writeragent/blob/master/docs/writeragent-architecture.md) · [docs/framework/formal-verification.md](https://github.com/KeithCu/writeragent/blob/master/docs/framework/formal-verification.md) |
| **Model Context Protocol (MCP)** | [docs/mcp-protocol.md](https://github.com/KeithCu/writeragent/blob/master/docs/mcp-protocol.md) · [docs/mcp-client.md](https://github.com/KeithCu/writeragent/blob/master/docs/mcp-client.md) |
| **Embeddings & Search** | [docs/embeddings.md](https://github.com/KeithCu/writeragent/blob/master/docs/embeddings.md) |
| **Benchmarks** | [docs/eval/benchmarks.md](https://github.com/KeithCu/writeragent/blob/master/docs/eval/benchmarks.md) |
| **Localization (34 translated + English source)** | [docs/framework/localization.md](https://github.com/KeithCu/writeragent/blob/master/docs/framework/localization.md) |
| **Code Explorer** | [DeepWiki](https://deepwiki.com/KeithCu/writeragent) |
| **Cursor / Agent Skills** | [cursor-libreoffice](https://github.com/KeithCu/cursor-libreoffice) · [libreoffice-skill](https://github.com/KeithCu/libreoffice-skill) |

### Under the hood

Every operation runs through a formally verified finite state machine, with strict type checking and static analysis. In development, a thread guard proxy catches thread-unsafe UNO calls when they happen instead of letting them cause random freezes. A mock-LLM sidebar suite (the world's worst LLM) proves that Stop, hangs and errors recover end to end.

![State machine architecture](Showcase/full_super_unified_complete.png)

---

## Project Evolution

A chronicle of building a Python runtime and AI suite inside LibreOffice:

- **Week 1**: [Initial fork, sidebar chat, multi-turn tools, and async streaming](https://keithcu.com/wordpress/?p=5060)
- **Week 2 & 3**: [MCP, research sub-agent, voice support, and evaluation dashboard](https://keithcu.com/wordpress/?p=5112)
- **Week 4–6**: [State machines, formal verification, and specialized toolsets](https://keithcu.com/wordpress/?p=5245)
- **Week 6 & 7**: [Async grammar checking and TeX import support](https://keithcu.com/wordpress/?p=5276)
- **Week 8+**: [NumPy compute bridge, `=PY()`](https://keithcu.com/wordpress/?p=5310)

---

## Contributing & Development

[![Ask DeepWiki](https://deepwiki.com/badge.svg)](https://deepwiki.com/KeithCu/writeragent)
[Discussions](https://github.com/KeithCu/writeragent/discussions)

**Prerequisites:** Python 3.11–3.13 for development (pinned to **3.13** via [`.python-version`](.python-version)), [uv](https://docs.astral.sh/uv/). Run `make check-setup` to verify. On macOS: install `make`, `gettext`.

```bash
git clone https://github.com/KeithCu/writeragent.git
cd writeragent
uv python install 3.13
uv sync
make deploy          # Builds & installs WriterAgent.oxt (or: make deploy writer)
make test
make help
```

To build and test the standalone extension variants:
```bash
# Standalone Python / NumPy compute suite (LibrePy)
make build-core      # Produces build/LibrePy.oxt
make deploy-core     # Installs LibrePy.oxt (removes WriterAgent)

# Standalone Harper grammar checker (LibreHarper)
make build-harper    # Produces build/LibreHarper.oxt
make deploy-harper   # Installs LibreHarper.oxt
```

See [AGENTS.md](AGENTS.md) (invariants), [docs/repo-map.md](docs/repo-map.md) (entry points), and [docs/scripting/librepy-split.md](docs/scripting/librepy-split.md) for architecture details.

---

## Credits

| Project | Contribution |
| :--- | :--- |
| [localwriter](https://github.com/balisujohn/localwriter) | Original Writer LLM extension (John Balis) |
| [LibreCalc AI Assistant](https://extensions.libreoffice.org/en/extensions/show/99509) | Calc AI foundation and inspiration |
| [LibreOffice MCP Extension](https://github.com/quazardous/mcp-libre) | MCP server patterns, Makefile, tool registry |
| [Hermes Agent](https://github.com/NousResearch/hermes-agent) | Tool-call parsers, JSON repair, memory patterns |
| [latex2mathml](https://github.com/roniemartinez/latex2mathml) | LaTeX → MathML |
| [mathml-to-latex](https://github.com/asnunes/py-mathml-to-latex) | MathML → LaTeX (Writer formula export) |
| [isodate](https://github.com/gweis/isodate) | ISO 8601 duration support (vendored) |

---

## License

**GNU GPL v3 (or later)** — see [`LICENSE`](LICENSE). Originally MPL 2.0; relicensed in 2026 for stronger reciprocity and library compatibility.

| Year | Contribution | Contributor |
| :--- | :--- | :--- |
| 2024 | Original release | John Balis |
| 2025–2026 | Config, registries, build system | quazardous |
| 2026 | Calc integration (originally MIT) | LibreCalc AI Assistant |
| 2026 | Modifications and relicensing | KeithCu |
