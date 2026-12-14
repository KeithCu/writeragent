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

WriterAgent adds a chat sidebar that can read, edit and build your documents, and lets you run Python, NumPy and pandas right inside spreadsheet cells. Use a local model through [Ollama](https://ollama.com/) or any OpenAI-compatible service such as [OpenRouter](https://openrouter.ai/) or [Together.AI](https://www.together.ai/). With a local model, your documents stay on your computer, unless you use Web or Deep Research or turn on other online services.

**[Download the latest release](https://github.com/KeithCu/writeragent/releases/latest)** · [Feature index](https://github.com/KeithCu/writeragent/blob/master/docs/features.md) · [Install guide](https://github.com/KeithCu/writeragent/blob/master/docs/install-troubleshooting.md) · [NumPy in LibreOffice](https://github.com/KeithCu/writeragent/blob/master/docs/enabling_numpy_in_libreoffice.md) · [Discussions](https://github.com/KeithCu/writeragent/discussions)

![WriterAgent chat sidebar building a spreadsheet dashboard](https://raw.githubusercontent.com/KeithCu/writeragent/master/Showcase/Sonnet46Spreadsheet.png)

## What you can do with it

- ✍️ **Write and edit by asking.** Ask the sidebar to restructure a report, rewrite a section, fix a table or add footnotes, and your formatting stays intact.
- 📊 **Analyze data with Python in a cell.** Run NumPy and pandas on a Calc range with built-in statistics and charts, or ask the sidebar to build a whole dashboard for you.
- 🔎 **Research the web.** Web Research and Deep Research search several sources and write a cited summary or report into your document.
- 📐 **Make diagrams, slides and images.** Flowcharts and connectors in Draw, slides and speaker notes in Impress, and image generation or editing in any app.
- ✅ **Check grammar as you type,** offline on your own machine or with an online checker.
- 🎙️ **Talk and listen.** Dictate prompts, and hear answers read aloud.
- 🔌 **Plug in other agents.** Let your coding tools and AI apps work on open documents, or bring outside agents and tools into the sidebar.

## Choose a package

The project ships three extensions. **Install only one at a time.**

| Package | Best for | What's included |
| :--- | :--- | :--- |
| 🤖 **[WriterAgent](https://github.com/KeithCu/writeragent/blob/master/docs/features.md)** (`WriterAgent.oxt`) | Most people | Everything in LibrePy and LibreHarper, plus the AI sidebar, `=PROMPT()`, web research, the Calc → Python converter, and the MCP server and client |
| 🐍 **[LibrePy](https://github.com/KeithCu/writeragent/blob/master/docs/scripting/librepy-split.md)** (`LibrePy.oxt`) | Python without AI | Python runtime, `=PY()`, NumPy, pandas, SymPy, Python editor (CodeMirror or Monaco), Jupyter **File → Open** for `.ipynb`, domain helpers, OCR. No AI or MCP; this is the build aimed at inclusion in LibreOffice itself |
| ✍️ **LibreHarper** (`LibreHarper.oxt`) | Grammar only | The offline [Harper](https://github.com/Automattic/harper) grammar checker for Writer, listed under **Writing Aids** in LibreOffice’s language settings |

## Quick start

1. **Install.** Download your package from **[the latest release](https://github.com/KeithCu/writeragent/releases/latest)** and double-click it, or use **Tools → Extension Manager → Add**.
2. **Restart** LibreOffice.
3. **Connect a model** (WriterAgent). Open **WriterAgent → Settings** and enter an endpoint and model: `http://localhost:11434` for a local [Ollama](https://ollama.com/) (no key needed), or an API key for [OpenRouter](https://openrouter.ai/) or [Together.AI](https://www.together.ai/). No GPU? Try [OpenRouter's free models](https://openrouter.ai/collections/free-models).
4. **Open the chat** (WriterAgent). Choose **View → Sidebar**, then the **WriterAgent** deck.
5. **Try it** (WriterAgent). Select a paragraph and type `/shorten` or `/proofread`, or ask in your own words, such as "Add a table of contents" in Writer or "Chart sales by month" in Calc.

**LibreHarper** needs no configuration: it downloads the Harper engine automatically on first use and checks weekly for a newer one. Grammar checking itself runs offline in Writer. **For Python** (LibrePy or WriterAgent): open **WriterAgent → Settings → Python** (or **LibrePy → Settings → Python**), point it at a Python environment, and click **Test** to check that NumPy and pandas are found. The [NumPy guide](https://github.com/KeithCu/writeragent/blob/master/docs/enabling_numpy_in_libreoffice.md) walks through it.

**Shortcuts** (WriterAgent, in Writer and Calc): **Ctrl+Q** has the AI continue the selected text, and **Ctrl+E** rewrites the selection from your instruction.

> **Tabbed or ribbon UI?** The menubar is hidden there, so use the buttons at the top of the **WriterAgent** chat sidebar or the **Python** sidebar (Writer and Calc): Settings `⚙`, Run Python `🐍`, LaTeX math or Edit cell, search `🔍` (WriterAgent chat only), and the full menu under `☰`.

More help: the **[Install and Troubleshooting Guide](https://github.com/KeithCu/writeragent/blob/master/docs/install-troubleshooting.md)**.

---

## Features in detail

### ✍️ Writing and editing (Writer)

- **Sidebar chat that edits your document.** The assistant reads the document's structure and makes multi-step edits with tools, handing deeper jobs to [specialized sub-agents](https://github.com/KeithCu/writeragent/blob/master/docs/writer/specialized-toolsets.md) for page layout, tables, footnotes, bookmarks, track changes, forms, indexes and tables of contents, watermarks, and CJK ruby (furigana).
- **Formatting is kept.** Redlines and section rewrites keep bold, italics, highlights, font sizes, tables and nested lists intact.
- **Review before it lands.** Set **Agent edit review** in Settings to **Record**, and AI edits arrive as normal tracked changes you accept or reject. [Reviewable edits](https://github.com/KeithCu/writeragent/blob/master/docs/writer/reviewable-agent-edits.md)
- **Modes for bigger jobs.** Switch the sidebar between Chat, Image, Web Research, Deep Research, Brainstorming (talk an idea through to a spec) and Writing Plan (outline, then draft section by section).
- **Slash commands.** Type `/` for quick actions: `/summarize`, `/proofread`, `/shorten`, `/expand`, `/tone`, `/translate`, `/explain`, `/remember`, `/undo` and more. [Slash commands](https://github.com/KeithCu/writeragent/blob/master/docs/chat/slash-commands.md)
- **Web research with citations.** A private [smolagents](https://github.com/huggingface/smolagents) loop searches DuckDuckGo, reads several pages, and updates your document with sources. [Agent Search](https://github.com/KeithCu/writeragent/blob/master/docs/chat/search.md)
- **Real-time grammar and proofreading.** [Harper](https://github.com/Automattic/harper) (fast and offline; its engine downloads automatically on first use and updates weekly), [LanguageTool](https://languagetool.org), or an LLM, with detection of mixed-language sentences. [Details](https://github.com/KeithCu/writeragent/blob/master/docs/writer/grammar-checker-plan.md)
  - **How Harper gets installed:** the first time grammar checking runs, WriterAgent (or LibreHarper) downloads the `harper-ls` engine for your platform from [Harper's GitHub releases](https://github.com/Automattic/harper/releases), checks its SHA-256 digest, and keeps it in a `harper` folder in your LibreOffice user profile. It also checks for a new Harper release at most once a week and downloads it automatically; if an update fails, it keeps using the version it has. A `harper-ls` already on your `PATH` is used instead, with no download. On an offline or air-gapped machine, let grammar checking run once in Writer while connected so the engine is in place.
- **Math and LaTeX.** LaTeX and MathML become native, editable LibreOffice Math objects. [Math Guide](https://github.com/KeithCu/writeragent/blob/master/docs/writer/math-tex.md)
- **Voice in and out.** Dictate to the agent and hear replies spoken, with local Kokoro or Piper voices or your LLM endpoint.

### 🐍 Python and data (Calc and Writer)

- **`=PY()` formulas in Calc.** Run Python, NumPy and pandas in cells, with results that spill into neighboring cells, a kernel shared across the workbook, and saved scripts.
  - `=PY("np.mean(data)"; A1:A10)` computes statistics on a range.
  - `=PY("data.to_pandas(date_cols=True)"; A1:C10)` loads a range into pandas with types and dates parsed.
  - [NumPy in LibreOffice Guide](https://github.com/KeithCu/writeragent/blob/master/docs/enabling_numpy_in_libreoffice.md) · [Data Shapes & Type Mapping](https://github.com/KeithCu/writeragent/blob/master/docs/calc/py-data-shapes.md)
- **`=PROMPT()` formulas** *(WriterAgent)*. Send a short request to your model from a cell, such as `=PROMPT("Summarize:" & CHAR(10) & TEXTJOIN(CHAR(10); TRUE; A1:B10))`. [=PROMPT()](https://github.com/KeithCu/writeragent/blob/master/docs/calc/prompt-function.md)
- **A real code editor.** CodeMirror by default, Monaco optional, with highlighting, autocomplete and diagnostics, for cell code or **Run Python Script**.
- **Ready-made analysis helpers.** EDA, outlier detection, OLS regression, KMeans clustering, Monte Carlo, SymPy algebra, plotting and unit conversion (`convert_quantity(60, "mph", "m/s")` → `26.8224 m/s`). [Domain Reference](https://github.com/KeithCu/writeragent/blob/master/docs/scripting/numpy-domains.md) · [Analysis Helpers](https://github.com/KeithCu/writeragent/blob/master/docs/calc/analysis-tools.md)
- **Spreadsheet → Python converter** *(WriterAgent)*. Turns 235+ Calc and Excel functions into Python using the built-in `calc.*` library, keeping constants, dates and cell formats. [Details](https://github.com/KeithCu/writeragent/blob/master/docs/calc/spreadsheet-to-python-import.md)
- **Offline OCR.** Pull text from images and scans into Writer and Calc with Docling. [Vision Guide](https://github.com/KeithCu/writeragent/blob/master/docs/images/recognition.md)
- <img src="https://github.com/KeithCu/writeragent/raw/master/Showcase/jupyter_logo.png" alt="Jupyter logo" height="22" align="absmiddle"> **Jupyter notebooks.** **File → Open** a `.ipynb` (or double-click it, or run `soffice notebook.ipynb`) to get a Writer document with markdown, editable code and ▶ run buttons on a shared Python kernel. [Jupyter in Writer](https://github.com/KeithCu/writeragent/blob/master/docs/writer/jupyter-notebook-import.md)

### 📐 Diagrams, slides and images (Draw and Impress)

- **Diagrams and presentations.** Create and style flowcharts, shapes, connectors, speaker notes and slide transitions from chat or Python. PPT-Master mode builds a deck from a topic using your Python environment. [Details](https://github.com/KeithCu/writeragent/blob/master/docs/draw/impress-specialized-toolsets.md)
- **Image creation and editing.** Generate an image from a prompt, or edit a selected picture in place, using the same endpoint as chat. Works in Writer, Calc, Draw and Impress. [Image Generation](https://github.com/KeithCu/writeragent/blob/master/docs/images/generation.md)

### 🧠 Working across documents

- **Document structure the AI understands.** The LO-DOM tree gives the agent headings, sections, tables and how they relate across the whole document. [Semantic Tree](https://github.com/KeithCu/writeragent/blob/master/docs/writer/lo-dom-semantic-tree.md)
- **Search nearby files and remember.** Ask about other documents in the same folder through local embeddings and hybrid search, with memory that carries across sessions. [Embeddings](https://github.com/KeithCu/writeragent/blob/master/docs/embeddings.md) · [Memory](https://github.com/KeithCu/writeragent/blob/master/docs/archive/hermes-agent-patterns.md)

### 🔌 Agents and integrations

- **MCP server.** Let external tools and agents (Cursor, Claude Desktop, LM Studio) read and edit your open documents at `http://localhost:18765/mcp`. [MCP Protocol](https://github.com/KeithCu/writeragent/blob/master/docs/mcp-protocol.md)
- **MCP client.** Give the sidebar chat tools from your own MCP servers, such as email, calendar or notes on a home server. Add them under **Settings → Integrations**; each call asks before it runs unless you trust that server's read-only tools. [MCP Client](https://github.com/KeithCu/writeragent/blob/master/docs/mcp-client.md)
- **Other agents as the chat engine.** Switch the sidebar to [Hermes](https://github.com/NousResearch/hermes-agent), [Claude Code](https://docs.anthropic.com/en/docs/claude-code), [Mistral Vibe](https://github.com/mistralai/mistral-vibe), [Grok Build](https://zed.dev/acp/agent/grok-build), [OpenCode](https://opencode.ai/docs/acp/) or [Antigravity](https://antigravity.google/docs/cli/acp/) over ACP. (Antigravity runs `agy` with args `acp`; sign in once with `agy` or `agy acp --login`. That login is agy's own, not a WriterAgent API key.) Also: [Cursor Plugin](https://github.com/KeithCu/cursor-libreoffice) · [LO Skill](https://github.com/KeithCu/libreoffice-skill)

### 🔒 Privacy and safety

- **Local first.** With a local model, your documents stay on your machine. Web and Deep Research are the exception: their search queries go to DuckDuckGo, and **Prompt for Web Research** in Settings makes them ask first. Harper grammar and Docling OCR run offline; Harper fetches its engine on first use and checks for updates weekly, and Docling needs its model files downloaded once.
- **Keys in your keychain.** API keys and tokens go into your operating system's credential store. If there is none, or it refuses the save, they're kept in plain text in `writeragent.json`.
- **Python is sandboxed by default.** Network, file system, OS command and extra-module access are all off until you turn them on in **Settings → Python**. (The external compute service doesn't follow these settings yet.)
- **Crash-safe.** NumPy runs in a separate process in your own environment, so a bug in a script can't take LibreOffice down.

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

![Sonnet 4.6 Visual](Showcase/Sonnet46ArchDiagram.jpg)

---

## Benchmarks: which model should I use?

WriterAgent's **Eval-1 LLM Evaluation Suite** gives each model real Writer, Calc and Draw jobs, such as reformatting a document, recalculating taxes, or drawing the American flag from shapes. The model works through the same tools the sidebar uses, and the suite scores the exported document. **Correctness** is the average task score from 0 to 1. **Value** is correctness² divided by dollars per task, and the table is ranked by it.

**In short:** `openai/gpt-oss-120b` gives by far the most correctness per dollar. Claude Sonnet 5.5, Claude Opus 5.5, Gemini 4 Neon and Gemini 4 Hydrogen score highest outright.

**How this board was run:** 41 models × 19 tasks, dual-lane (in-memory tasks plus native headless LibreOffice for the two tasks that need it: the flag drawn with Python shapes, `python_shapes_flag`, and `org_chart_gen`). Rows that hit an infrastructure error or the tool-round limit were retried with `max_tool_rounds=50`. The org-chart code check is too lenient, so org charts were also scored by hand from the rendered gallery, and those hand scores override it. Full methodology: [docs/eval/benchmarks.md](https://github.com/KeithCu/writeragent/blob/master/docs/eval/benchmarks.md).

![Cost–quality Pareto fronts](docs/eval/pareto-fronts-2026-12-06.svg)

Distance-to-frontier view: [docs/eval/pareto-distance-2026-12-06.svg](https://github.com/KeithCu/writeragent/blob/master/docs/eval/pareto-distance-2026-12-06.svg).

| Model | Correctness<br>avg task score (0–1) | Value<br>Correctness² ÷ $/task |
| ----- | ----- | ----- |
| openai/gpt-oss-120b | 0.921 | 803 |
| openai/gpt-oss-20b | 0.759 | 524 |
| poolside/laguna-xs-2.1 | 0.838 | 358 |
| upstage/solar-pro4 | 0.716 | 352 |
| google/gemma-4-31b-it | 0.861 | 330 |
| upstage/solar-mini-4-5 | 0.711 | 268 |
| google/gemma-4-26b-a4b-it | 0.701 | 216 |
| qwen/qwen4-35b-a3b | 0.929 | 210 |
| bytedance-seed/seed-2.0-mini | 0.861 | 179 |
| poolside/laguna-s-2.1 | 0.777 | 175 |
| meta/muse-spark-1.3-contributor | 0.981 | 147 |
| openai/gpt-6-luna | 0.873 | 139 |
| inception/mercury-3 | 0.906 | 136 |
| prism-ml/ternary-bonsai-2-27b | 0.843 | 129 |
| meta/muse-ember | 0.922 | 113 |
| anthropic/claude-haiku-5.5 | 0.807 | 111 |
| z-ai/glm-5.3-flash | 0.856 | 87 |
| deepseek/deepseek-v4.1-flash | 0.921 | 83 |
| nvidia/nemotron-3.5-super-vl | 0.932 | 79 |
| ibm-granite/granite-4.2-8b | 0.757 | 77 |
| liquid/lfm-2.5-24b-a2b | 0.589 | 69 |
| qwen/qwen3.8-flash | 0.865 | 67 |
| mistralai/mistral-small-2603 | 0.583 | 64 |
| meta/muse-glimmer-30b | 0.923 | 60 |
| thinkingmachines/inkling-2-small | 0.885 | 54 |
| google/gemini-3.5-flash-lite | 0.708 | 49 |
| nvidia/nemotron-3-super-120b-a12b | 0.861 | 47 |
| nvidia/nemotron-3.5-lightning | 0.395 | 46 |
| thinkingmachines/inkling-2-mini | 0.774 | 24 |
| cohere/command-a-plus | 0.694 | 17 |
| google/gemini-4-hydrogen | 0.985 | 14 |
| amazon/ergo-1.0 | 0.928 | 14 |
| reflection/beam-1.0-501b-a23b | 0.879 | 14 |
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
