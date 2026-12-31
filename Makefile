# Makefile — WriterAgent extension build & dev tools.
# Copyright (c) 2024 John Balis
# Copyright (c) 2025-2026 quazardous (registries, build system)
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
#
# Cross-platform: detects Windows vs Linux/macOS and calls .ps1 or .sh scripts.
#
# Build:
#   make build                     Build .oxt (all modules auto-discovered)
#   make xcu                       Generate XCS/XCU from Python config schemas
#   make clean                     Remove build artifacts
#
# Dev workflow:
#   make deploy                    Build + register once (if needed) + hot-sync to LO cache
#   make cache                     Hot-sync to LO cache only (after a prior make deploy)
#   make dev-deploy-remove         Remove legacy share\extensions symlink (Windows migration)
#
# LibreOffice:
#   make lo-start                  Launch LO with debug logging
#   make lo-start-full             Launch LO with verbose logging
#   make lo-kill                   Kill all LO processes
#
# Cache:
#   make clean-cache               Repair extension cache
#   make nuke-cache                Wipe entire extension cache
#   make unbundle                  Remove bundled dev symlink
#
# Info:
#   make help                      Show this help

EXTENSION_NAME = WriterAgent
LIBREPY_EXTENSION_ID = org.extension.librepy
LIBREPY_OXT = build/LibrePy.oxt
LIBREHARPER_EXTENSION_ID = org.extension.libreharper
LIBREHARPER_OXT = build/LibreHarper.oxt
LO_DEBUG_LOG = $(LO_CONF)/user/config/writeragent_debug.log
COMPONENTS := writer calc draw impress
SELECTED_COMPONENT := $(filter $(COMPONENTS),$(MAKECMDGOALS))


# ── Local overrides (gitignored) ────────────────────────────────────────────
# Create Makefile.local with e.g. USE_DOCKER = 1
-include Makefile.local

# Set NO_RECORDING=1 to build without voice recording (excludes recording modules and Record button).
NO_RECORDING ?= 0

# Set USE_DOCKER=1 to build via Docker instead of local Python/PyYAML.
# Persistent: echo "USE_DOCKER = 1" > Makefile.local
# One-shot:   make deploy USE_DOCKER=1
USE_DOCKER ?=

# ── OS detection ─────────────────────────────────────────────────────────────

ifeq ($(OS),Windows_NT)
    # Use Git Bash as shell so Unix commands (sleep, rm, cat, tail...) work everywhere.
    # Run install.ps1 to ensure Git for Windows is installed.
    # Use 8.3 short path (Progra~1) to avoid spaces that break $(firstword) and SHELL.
    BASH_PATH := $(wildcard C:/Progra~1/Git/usr/bin/bash.exe)
    ifeq ($(BASH_PATH),)
        BASH_PATH := $(wildcard C:/Progra~1/Git/bin/bash.exe)
    endif
    ifeq ($(BASH_PATH),)
        BASH_PATH := $(wildcard C:/Program\ Files/Git/usr/bin/bash.exe)
    endif
    ifneq ($(BASH_PATH),)
        SHELL   := $(BASH_PATH)
    endif
    .SHELLFLAGS := --login -c
    MAKE    := "$(MAKE)"
    SCRIPTS = $(PROJECT_ROOT)/scripts
    RUN_SH  = powershell -ExecutionPolicy Bypass -File
    EXT     = .ps1
    PYTHON  = python
    RM_RF   = rm -rf
    MKDIR   = mkdir -p
    HOME_DIR = $(subst \,/,$(USERPROFILE))
    LO_CONF = $(HOME_DIR)/AppData/Roaming/LibreOffice/4
    # LibreOffice program dir is not in PATH on Windows; detect for unopkg.
    LO_PROGRAM := $(firstword $(wildcard C:/Progra~1/LibreOffice/program) $(wildcard C:/Progra~2/LibreOffice/program))
    ifneq ($(LO_PROGRAM),)
        UNOPKG := "$(LO_PROGRAM)/unopkg.exe"
    else
        UNOPKG := unopkg
    endif
else
    SCRIPTS = $(PROJECT_ROOT)/scripts
    RUN_SH  = bash
    EXT     = .sh
    PYTHON  ?= python3
    RM_RF   = rm -rf
    MKDIR   = mkdir -p
    UNAME_S := $(shell uname -s 2>/dev/null)
    ifeq ($(UNAME_S),Darwin)
    LO_CONF := $(HOME)/Library/Application Support/LibreOffice/4
    else
    LO_CONF := $(HOME)/.config/libreoffice/4
    endif
    HOME_DIR = $(HOME)
    UNOPKG := unopkg
endif

# Lower CPU (and best-effort I/O when ionice is available) priority for test,
# typecheck, lint, and formal-verification targets on Linux so heavy runs do
# not slow down interactive work (Windows has no nice/UNAME_S; macOS stays at
# default priority). Override with NICE= to disable or e.g. NICE='nice -n 5'.
ifeq ($(UNAME_S),Linux)
    ifneq ($(shell command -v ionice 2>/dev/null),)
        NICE ?= nice -n 10 ionice -t -c2 -n7
    else
        NICE ?= nice -n 10
    endif
endif
NICE ?=
# Type checkers, linters and formatters run 5 nice levels below tests, fuzz,
# CrossHair and UNO runs (plain NICE) so a parallel test run keeps priority.
# Works only within one terminal or systemd unit, and not at nice 19 or under
# SCHED_IDLE (e.g. bot shells started by node, which ananicy-cpp makes idle).
# NICE= turns off both NICE and TYPECHECK_NICE.
TYPECHECK_NICE = $(if $(strip $(NICE)),nice -n 5 $(NICE))

# Directory of *this* Makefile, not $(CURDIR), so invoking `make -f <repo>/Makefile`
# from another directory resolves repo paths and recursive $(MAKE) calls
# correctly.
PROJECT_ROOT := $(abspath $(dir $(firstword $(MAKEFILE_LIST))))
# Prefer project .venv so "make test" uses venv even when shell isn't activated
ifneq ($(wildcard $(PROJECT_ROOT)/.venv/bin/python),)
    PYTHON := $(PROJECT_ROOT)/.venv/bin/python
endif
OPENGREP_DIR := tests/semgrep
OPENGREP_CONFIGS := \
	build/uno_thread_safety.yml \
	$(OPENGREP_DIR)/writeragent_security.yml \
	$(OPENGREP_DIR)/third_party/semgrep-rules \
	$(OPENGREP_DIR)/third_party/trailofbits
# Mirror tests/semgrep/semgrepignore (opengrep --semgrepignore-filename accepts basename only).
OPENGREP_EXCLUDES := --exclude=plugin/contrib --exclude=plugin/lib
OPENGREP_SCAN_FLAGS := --error --severity ERROR --taint-intrafile $(OPENGREP_EXCLUDES)
OPENGREP_ENV := SEMGREP_SEND_METRICS=off
ifeq ($(OS),Windows_NT)
ifneq ($(wildcard $(PROJECT_ROOT)/.venv/Scripts/python.exe),)
    PYTHON := $(PROJECT_ROOT)/.venv/Scripts/python.exe
endif
endif
ifeq ($(origin LO_PYTHON),undefined)
LO_PYTHON := $(shell "$(PYTHON)" "$(SCRIPTS)/lo_paths.py" find lo-python)
endif
ifneq ($(origin LO_PYTHON_ENV),undefined)
export LO_PYTHON_ENV
endif

# Optional PySpector CLI (console script; no python -m). Not part of make test.
ifeq ($(OS),Windows_NT)
    PYSPECTOR := $(PROJECT_ROOT)/.venv/Scripts/pyspector.exe
else
    PYSPECTOR := $(PROJECT_ROOT)/.venv/bin/pyspector
endif
OPENGREP := $(shell "$(PYTHON)" $(SCRIPTS)/opengrep_path.py 2>/dev/null)
ifeq ($(OPENGREP),)
ifeq ($(OS),Windows_NT)
    OPENGREP := $(PROJECT_ROOT)/bin/opengrep.exe
else
    OPENGREP := $(PROJECT_ROOT)/bin/opengrep
endif
endif

# ── Phony targets ────────────────────────────────────────────────────────────

.PHONY: help build build-no-recording release release-verify release-no-test release-build update-xml update-xml-core update-xml-harper repack repack-deploy register-built-oxt manifest manifest-core manifest-harper rdb-core build-core build-compute build-core-native deploy-core register-librepy-oxt build-harper deploy-harper register-libreharper-oxt xcu clean \
        native build-native clean-native update-vec sync-vec \
        proxy-stubs proxy-stubs-check \
        openrouter-catalog \
        install install-force uninstall cache \
        dev-deploy dev-deploy-remove \
        lo-start lo-start-full lo-kill lo-restart \
        clean-cache nuke-cache nuke-cache-force unbundle \
        log log-tail lo-log test test-bot test-full pytest test-uno test-uno-full test-uno-shard test-uno-nightly test-roundtrip test-roundtrip-suites test-uno-soak test-mock-sidebar sidebar-fuzz mcp-live-fuzz mcp-typing-check demo-video test-run test-durations slowtests vhs compute-fuzz chat-fuzz compute-mix test-visible lo-test-threadguard lo-test-threadguard-visible typecheck typecheck-full _typecheck-full-run check-ext check-setup deploy ensure-uno _check-lo-python \
        verify crosshair-check crosshair-cover crosshair-check-all crosshair-check-all-medium crosshair-check-all-deep \
        crosshair-cover-all crosshair-cover-all-medium crosshair-cover-all-deep \
        lo-start-log opengrep-lint opengrep-lint-incr opengrep-lint-advisory opengrep-rules-sync opengrep-rules-audit uno-thread-lint uno-thread-lint-advisory opengrep-install coverage coverage-all \
        writer calc draw impress \
        set-config vendor docker-build compile-translations compile-translations-core extract-strings merge-translations refresh-pot auto-translate reset-lang preview-translations check ty mypy pyright pyrefly bandit bandit-incr pyspector pyspector-incr pyspector-report ty-run mypy-run mypy-incr-run pyright-run basedpyright basedpyright-run basedpyright-incr-run basedpyright-full-run pyrefly-run \
        ruff ruff-fix ruff-for-build bare-underscore-check ruff-format-check ruff-format-grammar vulture \
        eval-deps eval-ab run_eval run_eval-smoke run_eval-lo-scripted schema-docs mock-llm

# ── Help ─────────────────────────────────────────────────────────────────────

help:
	@echo ""
	@echo "WriterAgent — build & dev targets"
	@echo "================================="
	@echo ""
	@echo "Build:"
	@echo "  make build                  Build .oxt with tests (regular build, no Cython)"
	@echo "  make build-native           Build .oxt with Cython accelerator"
	@echo "  make openrouter-catalog     Fetch Orca slim OpenRouter catalog + refresh default_models.py (network)"
	@echo "  make release                typecheck-full, then stripped-bundle tests in /tmp"
	@echo "                              (asserts, debug/info, deal stripped), then build/register"
	@echo "                              the release .oxt. (Cython if 'make native')"
	@echo "  make release-verify         Run stripped-bundle verification tests without full release build"
	@echo "  make release-no-test        Build release OXT and register it without running tests/verification"
	@echo "  make build-no-recording     Build .oxt without voice recording (no Record button)"
	@echo "  make build-core             Build standalone LibrePy.oxt (scientific Python)"
	@echo "  make build-compute          Build standalone compute_service bundle (build/bundle-compute/)"
	@echo "  make deploy-core            Build + install LibrePy (removes WriterAgent if present)"
	@echo "  make build-harper           Build standalone LibreHarper.oxt (Harper grammar only)"
	@echo "  make deploy-harper          Build + install LibreHarper (does not remove WriterAgent)"
	@echo "  make xcu                    Generate XCS/XCU from config schemas"
	@echo "  make schema-docs            Generate docs/writeragent-config-schema.md from module.yaml"
	@echo "  make clean                  Remove build artifacts"
	@echo ""
	@echo "Install:"
	@echo "  make deploy                 Build + register (first time only) + hot-sync; add writer/calc/draw/impress to also launch LO"
	@echo "  make register-built-oxt     Register build/WriterAgent.oxt via unopkg only (after make build)"
	@echo "  make install                Build + install via unopkg"
	@echo "  make install-force          Build + install (no prompts)"
	@echo "  make uninstall              Remove extension via unopkg"
	@echo "  make cache                  Hot-sync to LO cache only (skip build/register)"
	@echo ""
	@echo "Dev deploy:"
	@echo "  make dev-deploy             Hot-sync to LO cache (manifest regen; used internally by make deploy)"
	@echo "  make dev-deploy-remove      Remove legacy share\\extensions symlink (Windows migration)"
	@echo ""
	@echo "LibreOffice:"
	@echo "  make lo-start               Launch Writer (default) with debug logging"
	@echo "  make lo-start-full          Launch with verbose logging"
	@echo "  make log / make log-tail    Show or follow writeragent_debug.log (opt-in)"
	@echo "  make lo-kill                Kill all LO processes"
	@echo ""
	@echo "Cache:"
	@echo "  make clean-cache            Repair extension cache"
	@echo "  make nuke-cache             Wipe entire extension cache"
	@echo "  make unbundle               Remove bundled dev symlink"
	@echo ""
	@echo "Docker:"
	@echo "  make docker-build           Build .oxt in Docker (no local deps needed)"
	@echo "  USE_DOCKER=1                Use Docker for all build targets (deploy, install, ...)"
	@echo "                              Persistent: echo 'USE_DOCKER = 1' > Makefile.local"
	@echo ""
	@echo "Info:"
	@echo "  make check-setup            Verify dev stack (Python, LO, make, ...)"
	@echo "  make native                 Build Cython accelerator (default: x86-64)"
	@echo "                              Set WRITERAGENT_ARCH=x86-64-v[1-4] to override."
	@echo "  make check-ext              Verify extension is registered"
	@echo "  make set-config             List all config keys"
	@echo "  make test                   Run incremental typecheck + incremental pytest + incremental UNO tests"
	@echo "  make test-bot               Incremental pytest (tier=pr; PYTEST_TIER=all|nightly) and branch UNO tests (tier=pr; WRITERAGENT_UNO_TIER=all|nightly) via isolated uno-probe.sh (UNO skipped if probe absent)"
	@echo "  make test-full              Run typecheck (typecheck-full in CI), full pytest + LO tests + excel-py-roundtrip"
	@echo "  make pytest                 Unit pytest only (xdist -n auto; PYTEST_WORKERS=0 for serial; PYTEST_TIER=pr|nightly for one CI tier)"
	@echo "  make coverage               Unit pytest with coverage of plugin/ and compute_service/; HTML in htmlcov/"
	@echo "  make coverage-all           Unit pytest + PR-tier UNO coverage combined; HTML in htmlcov/"
	@echo "  WRITERAGENT_CI_DEBUG=1      Opt-in hang diagnostics (nodeid trail, faulthandler, --max-worker-restart=0)"
	@echo "  make mock-llm               Fake OpenAI chat server on :18766 (sidebar soak: scroll, tools, Stop, errors)"
	@echo "  make test-uno               Incremental UNO tests via testing_runner (3 parallel workers above 6 files; full suite on config/helper)"
	@echo "  make test-uno FILTER=…      Same; explicit FILTER=path or test_* name skips incremental selection"
	@echo "  make test-uno-full          Full UNO suite via testing_runner (serial live soffice)"
	@echo "  make test-uno-shard         Run one CI shard across parallel isolated workers (SHARD=N WORKERS=W TIER=pr)"
	@echo "  make test-uno-nightly       UNO tests that PR CI leaves to the nightly run"
	@echo "  make test-roundtrip         Full Writer read-then-write fixture matrix (WRITERAGENT_ROUNDTRIP_FULL=1)"
	@echo "  make test-roundtrip-suites  Other UNO suites using @roundtrip with WRITERAGENT_ROUNDTRIP_FULL=1 (--tier all, 3 workers)"
	@echo "  make test-uno-soak          Repeat Draw UNO (or FILTER=/PAIR=) in one soffice; REPEAT=20"
	@echo "  make test-mock-sidebar      Packet F+B+C+D+E+G+O+P+K+T+R mock-LLM sidebar (visible soffice, your user profile)"
	@echo "  make test-mock-sidebar FILTER=E   Packet letter (B/C/D/E/F/G/O/P/K/T/R), case id (e12 / g17 / p1 / k1 / t1), or test_* name"
	@echo "  make test-mock-sidebar FILTER=P   Dual Writer+Calc peer Packet (specialized-inner #673)"
	@echo "  make test-mock-sidebar FILTER=K   Packet K compaction smoke (PR1 #712 + PR2 #713)"
	@echo "  make sidebar-fuzz           Real-mouse sidebar click fuzzer in Xvfb+openbox (Linux only; MINUTES=5, SEED=..., REPLAY=...)"
	@echo "  make mcp-live-fuzz          MCP agents and a typing user in real LibreOffice (Linux only; MINUTES=5, SEED=..., REPLAY=...)"
	@echo "  make mcp-typing-check       Every MCP tool while the user types, and behind the user's document (Linux only; APP=calc, TOOL=sort_range, MODE=cursor)"
	@echo "  make excel-py-roundtrip     Excel↔DAG sample fidelity over PythonExcelSamples/"
	@echo ""
	@echo "Benchmarks (prompt optimization / eval):"
	@echo "  make eval-deps              uv pip install dspy-ai (after uv sync)"
	@echo "  make eval-ab                A/B prompt eval (SUITE=calc|writer|draw|all|string|lo, REPEATS=3, MODELS=..., TASKS=..., OUT_DIR=/tmp/wa-eval-ab)"
	@echo "  make run_eval               Run benchmark CLI (pass EVAL_ARGS=...)"
	@echo "  make run_eval-smoke         Quick smoke: one model, one example (gpt-oss-120b:nitro; needs a key)"
	@echo "  make run_eval-lo-scripted   Headless LO + scripted student (no API key)"
	@echo "  make test-run               make pytest with 6 xdist workers, then full serial UNO (no typecheck/bandit)"
	@echo "  make test-durations         Same filters as make pytest with --durations=40 (profile hotspots)"
	@echo "  make slowtests              Slow serialization once each: A/B fixtures, contracts/CrossHair, Hypothesis (vhs)"
	@echo "  make vhs                    Hypothesis serialization fuzz with verbose output (Hypothesis step of slowtests)"
	@echo "  make compute-fuzz           Multi-process compute-service concurrency fuzz (MINUTES=480, JOBS=N, REPLAY=path)"
	@echo "  make chat-fuzz              Multi-process chat-order concurrency fuzz (MINUTES=480, JOBS=N, REPLAY=path)"
	@echo "  make compute-mix            Real compute-service mixed workload with --rough --ocr (SECONDS=30, WORKBOOKS=4, SEED=7, OUT_DIR=build/compute-mix)"
	@echo "  make verify                 Pytest formal-verification suite (-k verification)"
	@echo "  make crosshair-check        CrossHair check on payload_codec.py (long; not in make test)"
	@echo "  make crosshair-cover        CrossHair cover on payload_codec.py (long; not in make test)"
	@echo "  make crosshair-check-all    CrossHair check every @deal. plugin module (regular: 25 iters / 5s + 120s wall; log: build/crosshair-check-all.log)"
	@echo "  make crosshair-check-all-medium  Same sweep, medium mode (75 iters / 20s + 600s wall). START_AT=42 resumes from module 42"
	@echo "  make crosshair-check-all-deep  Same sweep, deep mode (200 iters, no per-condition timeout / wall). START_AT=42 resumes from module 42"
	@echo "  make crosshair-cover-all    CrossHair cover every @deal. plugin module (regular: 25 iters / 5s + 120s wall; process pool; log: build/crosshair-cover-all.log)"
	@echo "  make crosshair-cover-all-medium  Same sweep, medium mode (75 iters / 20s + 600s wall). START_AT=42 resumes from module 42"
	@echo "  make crosshair-cover-all-deep  Same sweep, deep mode (200 iters, no per-condition timeout / wall). START_AT=42 resumes from module 42"
	@echo "  make test-visible           Run LO chart + grep UNO tests visibly (GUI) for processEventsToIdle / OLE queue"
	@echo "  make lo-test-threadguard    Run full in-LO suite with WRITERAGENT_UNO_THREAD_GUARD=1 (Layer B)"
	@echo "  make opengrep-lint          Opengrep UNO + security rules (ERROR; part of make typecheck-full)"
	@echo "  make opengrep-lint-advisory Same rules including WARNING-level nudges"
	@echo "  make opengrep-rules-sync    Refresh vendored third-party Opengrep rules"
	@echo "  make opengrep-rules-audit   Live registry sweep (p/python; manual triage only)"
	@echo "  make uno-thread-lint        Alias for make opengrep-lint"
	@echo "  make opengrep-install       Install Opengrep CLI (~/.local/bin or bin/opengrep)"
	@echo "  make typecheck              ruff-for-build and bare-underscore-check, then full ty + incremental basedpyright (staged/unstaged/untracked; run before each commit). CI=true or TYPECHECK_FULL=1 runs typecheck-full"
	@echo "  make typecheck-full         full-repo checkers including basedpyright library source and thread-safety-lint; used by CI and make release"
	@echo "  make thread-safety-lint     Standalone UNO thread-safety + deadlock AST check (included in typecheck-full, not default typecheck)"
	@echo "  make ensure-uno             Link system UNO into .venv if import uno fails (auto-run; exits non-zero if missing)"
	@echo "  make fix-uno                Same as ensure-uno with verbose output"
	@echo "  make mypy / make basedpyright / make pyrefly / make bandit   Single-tool runs (bandit: plugin/, excludes contrib + tests)"
	@echo "  make pyrefly                Experimental Meta Pyrefly checker (same scope as ty; not part of make test)"
	@echo "  make pyspector              PySpector AI/taint SAST on plugin/ (--ai; part of make typecheck-full; skipped on Windows if not installed)"
	@echo "  make pyspector-report       Same scan, write build/pyspector-report.json (optional report; skipped on Windows if not installed)"
	@echo "  make ruff                   Ruff lint (plugin tests scripts compute_service; excludes contrib/lib/demos; see pyproject.toml)"
	@echo "  make ruff-fix               Ruff with --fix; make ruff-format-check = ruff format --check plugin/"
	@echo "  make ruff-for-build         Ruff --fix then check (used by make build)"
	@echo "  make ruff-format-grammar    Ruff format ai_grammar_proofreader.py only (project line-length 320)"
	@echo "  make vulture                Dead code check with vulture and vulture_whitelist.py"
	@echo ""
	@echo "Translation:"
	@echo "  make translate-missing      Auto-translate missing strings with AI"
	@echo "  make reset-lang LANG=pt     Clear all translations for a language and reset to template"
	@echo ""

# ── Build ────────────────────────────────────────────────────────────────────

vendor:
	uv pip install --target vendor -r requirements-vendor.txt

ensure-uno:
	@"$(PYTHON)" scripts/fix_uno_import.py -q

fix-uno:
	@"$(PYTHON)" scripts/fix_uno_import.py

docker-build:
	UID=$$(id -u) GID=$$(id -g) docker compose -f builder/docker-compose.yml up --build
	@echo "Done: build/writeragent.oxt"

auto-translate:
	"$(PYTHON)" scripts/extract_strings.py --auto-translate

refresh-pot:
	"$(PYTHON)" scripts/extract_strings.py --pot-only

preview-translations: refresh-pot
	"$(PYTHON)" scripts/translate_missing.py --preview


ifeq ($(USE_DOCKER),1)
build: ty ruff-for-build preview-translations compile-translations
	@$(MAKE) docker-build
else
build: ty ruff-for-build preview-translations vendor manifest proxy-stubs compile-translations
	@echo "Building $(EXTENSION_NAME).oxt (with tests)..."
	"$(PYTHON)" $(SCRIPTS)/build_oxt.py --output build/$(EXTENSION_NAME).oxt $(if $(filter 1,$(NO_RECORDING)),--no-recording)
	@echo "Done: build/$(EXTENSION_NAME).oxt  (bundle in build/bundle/)"
endif

build-no-recording: ty ruff-for-build preview-translations vendor manifest proxy-stubs compile-translations
	@echo "Building $(EXTENSION_NAME).oxt (no voice recording)..."
	"$(PYTHON)" $(SCRIPTS)/build_oxt.py --no-recording --output build/$(EXTENSION_NAME).oxt
	@echo "Done: build/$(EXTENSION_NAME).oxt  (bundle in build/bundle/)"

# Full verification: typecheck-full (includes bandit + basedpyright library walk), then a stripped-with-tests tree in /tmp
# (tmpfs: faster compileall / pytest bytecode; asserts, debug/info logging, and deal stripped) so stripping doesn't break logic,
# then build the clean release oxt in build/.
schema-docs:
	$(PYTHON) $(SCRIPTS)/generate_config_schema_docs.py

release: clean
	@$(MAKE) schema-docs
	@$(MAKE) vendor compile-translations
	@$(MAKE) typecheck-full
	PYTHONPATH=. "$(PYTHON)" -m pytest tests/scripts/test_build_libreharper_oxt.py
	"$(PYTHON)" $(SCRIPTS)/release_verify.py --lo-python "$(LO_PYTHON)"
	@$(MAKE) release-build
	@$(MAKE) register-built-oxt

release-verify: vendor manifest proxy-stubs compile-translations
	"$(PYTHON)" $(SCRIPTS)/release_verify.py --lo-python "$(LO_PYTHON)"

release-no-test:
	@$(MAKE) release-build
	@$(MAKE) register-built-oxt

openrouter-catalog:
	"$(PYTHON)" scripts/sync_orca_openrouter_catalog.py
	$(TYPECHECK_NICE) "$(PYTHON)" -m ruff format plugin/framework/default_models.py

open-index:
	"$(PYTHON)" scripts/generate_open_index.py

update-xml:
	"$(PYTHON)" -c "import sys; sys.path.insert(0, '$(SCRIPTS)'); from manifest_registry import generate_update_xml; generate_update_xml('$(PROJECT_ROOT)', 'update.xml')"

update-xml-core:
	"$(PYTHON)" -c "import sys; sys.path.insert(0, '$(SCRIPTS)'); from manifest_registry import generate_update_xml; generate_update_xml('$(PROJECT_ROOT)', 'update-librepy.xml')"

update-xml-harper:
	"$(PYTHON)" -c "import sys; sys.path.insert(0, '$(SCRIPTS)'); from manifest_registry import generate_update_xml; generate_update_xml('$(PROJECT_ROOT)', 'update-libreharper.xml')"

release-build: auto-translate vendor manifest openrouter-catalog compile-translations update-xml schema-docs proxy-stubs-check
	@echo "Building $(EXTENSION_NAME).oxt (release, bundle without tests)..."
	"$(PYTHON)" $(SCRIPTS)/build_oxt.py --no-tests --output build/$(EXTENSION_NAME).oxt $(if $(filter 1,$(NO_RECORDING)),--no-recording)
	@echo "Done: build/$(EXTENSION_NAME).oxt  (bundle in build/bundle/)"



repack:
	@echo "Re-packing from build/bundle/..."
	"$(PYTHON)" $(SCRIPTS)/build_oxt.py --repack --output build/$(EXTENSION_NAME).oxt
	@echo "Done: build/$(EXTENSION_NAME).oxt"

repack-deploy: repack register-built-oxt
	@$(if $(SELECTED_COMPONENT),$(MAKE) lo-start-log COMPONENT=$(SELECTED_COMPONENT))

# Stop LibreOffice if running, then unopkg remove + add build/$(EXTENSION_NAME).oxt.
# Does not start LO (use ``make deploy`` with writer/calc/draw/impress, or ``make lo-start``).
# Also removes LibrePy: both OXTs register org.extension.writeragent.PythonFunction,
# so leaving LibrePy installed makes unopkg fail with "enabling: addin.py".
REGISTER_LOGS = --log "$(HOME_DIR)/writeragent.log" --log "$(HOME_DIR)/writeragent_agent.log" --log "$(HOME_DIR)/writeragent_debug.log" --log "$(LO_DEBUG_LOG)" --log "$(LO_CONF)/user/writeragent_debug.log" --log "$(LO_CONF)/user/writeragent_agent.log"

register-built-oxt:
	@echo "Registering build/$(EXTENSION_NAME).oxt..."
	"$(PYTHON)" scripts/lo_profile.py register --oxt build/$(EXTENSION_NAME).oxt --profile "$(LO_CONF)" --remove $(LIBREPY_EXTENSION_ID) --remove org.extension.writeragent $(REGISTER_LOGS)
	@echo "Registered org.extension.writeragent (start LibreOffice manually to load it)."

manifest:
	"$(PYTHON)" $(SCRIPTS)/generate_manifest.py

manifest-core:
	"$(PYTHON)" $(SCRIPTS)/build_librepy_oxt.py --manifest-only

rdb-core:
	# Bash-only (no Windows .ps1). CI without unoidl-write reuses the
	# committed XPythonFunction.rdb. GHA 33777144412 failed packaging
	# by routing this target through RUN_SH + EXT.
	bash "$(SCRIPTS)/rebuild_librepy_rdb.sh"

build-core: vendor manifest-core rdb-core compile-translations-core update-xml-core
	@echo "Building LibrePy.oxt (standalone core extension)..."
	"$(PYTHON)" $(SCRIPTS)/build_librepy_oxt.py --output $(LIBREPY_OXT) --skip-manifest
	@echo "Done: $(LIBREPY_OXT)  (bundle in build/bundle-librepy/)"

build-compute:
	"$(PYTHON)" $(SCRIPTS)/build_compute_bundle.py --output build/bundle-compute

build-core-native: native build-core

register-librepy-oxt:
	@echo "Registering $(LIBREPY_OXT)..."
	"$(PYTHON)" scripts/lo_profile.py register --oxt $(LIBREPY_OXT) --profile "$(LO_CONF)" --remove $(LIBREPY_EXTENSION_ID) --remove org.extension.writeragent $(REGISTER_LOGS)
	@echo "Registered $(LIBREPY_EXTENSION_ID) (start LibreOffice manually to load it)."

deploy-core: build-core register-librepy-oxt
	@$(if $(SELECTED_COMPONENT),$(MAKE) lo-start-log COMPONENT=$(SELECTED_COMPONENT))

manifest-harper:
	@echo "LibreHarper manifest is generated by scripts/build_libreharper_oxt.py from extension-harper/module.yaml"

build-harper: update-xml-harper
	@if [ ! -d vendor/json_repair ]; then \
		uv pip install --target vendor json-repair; \
	fi
	@echo "Building LibreHarper.oxt (Harper grammar Linguistic2 proofreader)..."
	"$(PYTHON)" $(SCRIPTS)/build_libreharper_oxt.py --output $(LIBREHARPER_OXT)
	@echo "Done: $(LIBREHARPER_OXT)  (bundle in build/bundle-libreharper/)"

register-libreharper-oxt:
	@echo "Registering $(LIBREHARPER_OXT)..."
	"$(PYTHON)" scripts/lo_profile.py register --oxt $(LIBREHARPER_OXT) --profile "$(LO_CONF)" --remove $(LIBREHARPER_EXTENSION_ID)
	@echo "Registered $(LIBREHARPER_EXTENSION_ID) (WriterAgent left installed if present)."

deploy-harper: build-harper register-libreharper-oxt
	@$(if $(SELECTED_COMPONENT),$(MAKE) lo-start-log COMPONENT=$(SELECTED_COMPONENT))

# Copy prebuilt writeragent_vec wheels from contrib/vec_pack into plugin/contrib/vec_pack (runtime import path).
sync-vec:
	$(MKDIR) plugin/contrib/vec_pack
	cp contrib/vec_pack/pack.* plugin/contrib/vec_pack/ 2>/dev/null || true

native:
	cd native/writeragent_vec && "$(PYTHON)" setup.py build_ext --inplace
	$(MKDIR) plugin/contrib/vec_pack
	cp native/writeragent_vec/src/writeragent_vec/*.so plugin/contrib/vec_pack/ 2>/dev/null || \
	cp native/writeragent_vec/src/writeragent_vec/*.pyd plugin/contrib/vec_pack/ 2>/dev/null || true
	# Strip debug symbols on Linux/macOS
	@if [ "$(OS)" != "Windows_NT" ]; then \
		strip plugin/contrib/vec_pack/*.so 2>/dev/null || true; \
	fi
	echo "try:" > plugin/contrib/vec_pack/__init__.py
	echo "    from .pack import fast_flatten_grid_2d, fast_flatten_grid_1d" >> plugin/contrib/vec_pack/__init__.py
	echo "except ImportError:" >> plugin/contrib/vec_pack/__init__.py
	echo "    fast_flatten_grid_2d = None" >> plugin/contrib/vec_pack/__init__.py
	echo "    fast_flatten_grid_1d = None" >> plugin/contrib/vec_pack/__init__.py

update-vec:
	@if [ -z "$(WHEELS_DIR)" ]; then \
		echo "Usage: make update-vec WHEELS_DIR=/path/to/wheels"; \
		exit 1; \
	fi
	"$(PYTHON)" scripts/update_vec_contrib.py "$(WHEELS_DIR)"

update-vec-fetch:
	"$(PYTHON)" scripts/update_vec_contrib.py --fetch

# Convenience target to build with Cython accelerator
build-native: native build

clean-native:
	$(RM_RF) native/writeragent_vec/build
	$(RM_RF) native/writeragent_vec/src/writeragent_vec/*.so
	$(RM_RF) native/writeragent_vec/src/writeragent_vec/*.pyd
	$(RM_RF) native/writeragent_vec/src/writeragent_vec/*.c

proxy-stubs: manifest
	"$(PYTHON)" scripts/generate_tool_proxies.py --output plugin/scripting/writeragent_api.py

proxy-stubs-check:
	"$(PYTHON)" scripts/generate_tool_proxies.py --check plugin/scripting/writeragent_api.py

xcu: manifest

clean: clean-native
	"$(PYTHON)" scripts/clean.py

# ── Install ──────────────────────────────────────────────────────────────────

install: build
	$(RUN_SH) $(SCRIPTS)/install-plugin$(EXT) --build-only=false

install-force: build
ifeq ($(OS),Windows_NT)
	$(RUN_SH) $(SCRIPTS)/install-plugin$(EXT) -Force
else
	$(RUN_SH) $(SCRIPTS)/install-plugin$(EXT) --force
endif

uninstall:
ifeq ($(OS),Windows_NT)
	$(RUN_SH) $(SCRIPTS)/install-plugin$(EXT) -Uninstall -Force
else
	$(RUN_SH) $(SCRIPTS)/install-plugin$(EXT) --uninstall --force
endif

cache:
ifeq ($(OS),Windows_NT)
	$(RUN_SH) $(SCRIPTS)/install-plugin$(EXT) -Cache
else
	$(RUN_SH) $(SCRIPTS)/install-plugin$(EXT) --cache
endif

# ── Dev deploy ───────────────────────────────────────────────────────────────

dev-deploy:
	$(RUN_SH) $(SCRIPTS)/dev-deploy$(EXT)

dev-deploy-remove:
ifeq ($(OS),Windows_NT)
	$(RUN_SH) $(SCRIPTS)/dev-deploy$(EXT) -Remove
else
	$(RUN_SH) $(SCRIPTS)/dev-deploy$(EXT) --remove
endif

# ── LibreOffice ──────────────────────────────────────────────────────────────

lo-start:
	WRITERAGENT_SET_CONFIG="$(WRITERAGENT_SET_CONFIG)" $(RUN_SH) $(SCRIPTS)/launch-lo-debug$(EXT) $(if $(COMPONENT),--$(COMPONENT))

lo-start-log:
	$(MAKE) lo-start COMPONENT=$(COMPONENT)
	@echo "Waiting for LO to load..."
	@sleep 12
	@echo "Plugin log: $(LO_DEBUG_LOG)"
	@echo "LO stderr:  $(HOME_DIR)/soffice-debug.log"
	@echo "Follow plugin log: make log-tail"

lo-start-full:
ifeq ($(OS),Windows_NT)
	$(RUN_SH) $(SCRIPTS)/launch-lo-debug$(EXT) -Full
else
	$(RUN_SH) $(SCRIPTS)/launch-lo-debug$(EXT) --full
endif

lo-kill:
	"$(PYTHON)" "$(SCRIPTS)/lo_kill.py" --all

# ── Cache management ─────────────────────────────────────────────────────────

clean-cache:
	$(RUN_SH) $(SCRIPTS)/clean-cache$(EXT)

nuke-cache:
ifeq ($(OS),Windows_NT)
	$(RUN_SH) $(SCRIPTS)/clean-cache$(EXT) -Nuke
else
	$(RUN_SH) $(SCRIPTS)/clean-cache$(EXT) --nuke
endif

unbundle:
ifeq ($(OS),Windows_NT)
	$(RUN_SH) $(SCRIPTS)/clean-cache$(EXT) -Unbundle
else
	$(RUN_SH) $(SCRIPTS)/clean-cache$(EXT) --unbundle
endif

nuke-cache-force:
	$(RM_RF) "$(LO_CONF)/user/uno_packages/cache"
	rm -f "$(LO_CONF)/user/extensions/tmp/extensions.pmap"
	@$(RM_RF) "$(LO_CONF)/user/extensions/tmp/extensions/"*.tmp_
	rm -f "$(LO_CONF)/.lock"

# ── Translation ──────────────────────────────────────────────────────────────
extract-strings:
	"$(PYTHON)" scripts/extract_strings.py

merge-translations:
	"$(PYTHON)" scripts/extract_strings.py --merge-only


add-language:
	mkdir -p locales/$(LANG)/LC_MESSAGES
	cp locales/writeragent.pot locales/$(LANG)/LC_MESSAGES/writeragent.po
	msgfmt -o locales/$(LANG)/LC_MESSAGES/writeragent.mo locales/$(LANG)/LC_MESSAGES/writeragent.po

reset-lang: refresh-pot
	@if [ -z "$(LANG)" ]; then echo "Usage: make reset-lang LANG=pt"; exit 1; fi
	@echo "Resetting $(LANG) to template..."
	$(MAKE) add-language LANG=$(LANG)

translate-missing:
	"$(PYTHON)" scripts/translate_missing.py --execute

compile-translations:
	"$(PYTHON)" $(SCRIPTS)/compile_translations.py

compile-translations-core:
	"$(PYTHON)" $(SCRIPTS)/build_librepy_locales.py


# ── Shortcuts ───────────────────────────────────────────────────────────────

lo-restart:
	$(MAKE) lo-kill
	sleep 3
	rm -f "$(LO_CONF)/.lock" "$(LO_CONF)/user/.lock"
	$(MAKE) lo-start

ifeq ($(OS),Windows_NT)
DEPLOY_CACHE_FLAGS = -NoGen
else
DEPLOY_CACHE_FLAGS = --no-gen
endif

deploy: build
	$(RUN_SH) $(SCRIPTS)/dev-deploy$(EXT) $(DEPLOY_CACHE_FLAGS)
	@$(if $(SELECTED_COMPONENT),$(MAKE) lo-start-log COMPONENT=$(SELECTED_COMPONENT))

writer calc draw impress:
	@$(if $(filter deploy repack-deploy,$(MAKECMDGOALS)),,@echo "Stand-alone 'make $@' is disabled. Use 'make deploy $@' to build and launch.")

log:
	@cat "$(LO_DEBUG_LOG)" 2>/dev/null || echo "No writeragent_debug.log found (expected at $(LO_DEBUG_LOG))"

log-tail:
	@tail -f "$(LO_DEBUG_LOG)"

lo-log:
	@cat $(HOME_DIR)/soffice-debug.log 2>/dev/null || echo "No soffice-debug.log found"

check-setup:
	$(RUN_SH) $(SCRIPTS)/check-setup$(EXT)

check-ext:
	@$(UNOPKG) list 2>&1 | head -10
	@echo "---"
	@"$(PYTHON)" -c "from plugin._manifest import MODULES; print('Manifest OK: %d modules, %d with config' % (len(MODULES), len([m for m in MODULES if m.get('config')])))"


# TYPECHECK_FULL=1: make typecheck runs typecheck-full. CI=true is ignored because
# agent shells (Grok CLI) set it too; PR CI passes TYPECHECK_FULL=1 explicitly.
_USE_FULL_TYPECHECK :=
ifneq ($(filter true 1,$(TYPECHECK_FULL)),)
_USE_FULL_TYPECHECK := 1
endif

# -j6 leaves a core free. Do not pass basedpyright --threads: it nests workers on this pool.
typecheck: manifest ruff-for-build bare-underscore-check
ifeq ($(_USE_FULL_TYPECHECK),1)
	@$(MAKE) _typecheck-full-run
else
	@echo "=== typecheck: ty + incremental basedpyright (parallel) ==="
	@$(MAKE) -j2 basedpyright-incr-run ty-run
endif

# Full-repo checkers including thread-safety-lint and basedpyright library-source walk.
typecheck-full: manifest ruff-for-build bare-underscore-check
	@$(MAKE) _typecheck-full-run

_typecheck-full-run:
	@echo "=== typecheck-full: basedpyright (library source) + bandit + opengrep + pyspector + ty + thread-safety + mypy (parallel) ==="
	@$(MAKE) -j6 basedpyright-full-run bandit opengrep-lint pyspector ty-run thread-safety-lint mypy-run

# Unit pytest only: no *_uno.py collection, no testing_runner / live soffice.
# Exact command: $(PYTHON) -m pytest tests -m "not slow and not integration" --ignore-glob='*_uno.py' (prefixed with $(NICE) on Linux)
# Default adds $(PYTEST_XDIST) (-n auto --dist=loadgroup). PYTEST_WORKERS=0 is serial.
# Default is pytest dots. Full stderr heartbeats (pytest: N / last= / idle)
# are opt-in: WRITERAGENT_PYTEST_PROGRESS=1. PR CI sets that in pr-ci.yml
# so a quiet tail still names the last nodeid. Local make pytest does not.
PYTEST_WORKERS ?= auto
ifeq ($(PYTEST_WORKERS),0)
PYTEST_XDIST :=
else ifeq ($(PYTEST_WORKERS),)
PYTEST_XDIST :=
else
PYTEST_XDIST := -n $(PYTEST_WORKERS) --dist=loadgroup
endif
# --max-worker-restart=0 on every GitHub Actions pytest (PR CI included), not
# only WRITERAGENT_CI_DEBUG=1. PR #823: pull_request tails died at ~7900 with
# Make SIGTERM / "The operation was canceled" and no "replacing crashed worker"
# line flushed; the same SHAs finished (including UNO) when ci_debug turned
# this flag on. xdist then prints the crashitem nodeid instead of cloning the
# dead worker (default restart budget is numprocesses*4). The clone must
# re-collect ~6k items; the controller loop_once has a 2s poll and no deadline,
# which is the 15-minute wedge after "replacing crashed worker gw3"
# (33447705893). pytest-timeout did not fire — gw3 vanished at 261s with no
# "Failed: Timeout" line. Local `make pytest` still allows restarts.
_PYTEST_NO_WORKER_RESTART :=
ifneq ($(filter true 1,$(GITHUB_ACTIONS)),)
_PYTEST_NO_WORKER_RESTART := 1
endif
ifeq ($(WRITERAGENT_CI_DEBUG),1)
_PYTEST_NO_WORKER_RESTART := 1
endif
ifeq ($(_PYTEST_NO_WORKER_RESTART),1)
PYTEST_CI_DEBUG_FLAGS := --max-worker-restart=0
else
PYTEST_CI_DEBUG_FLAGS :=
endif
# Per-test 300s thread-method backstop. It does not bound worker collection,
# sessionstart, or the xdist controller wait, and it cannot abort a native or
# subprocess block (33447705893: 261s gap, no Failed: Timeout). Not in
# pyproject addopts — vhs/slowtests need longer.
# PYTEST_TIER=pr leaves out the tests marked nightly, PYTEST_TIER=nightly runs only those; default is both (make test-bot defaults to pr).
PYTEST_TIER_MARK = $(if $(filter pr,$(PYTEST_TIER)), and not nightly)$(if $(filter nightly,$(PYTEST_TIER)), and nightly)
PYTEST_UNIT_FLAGS = -m "not slow and not integration$(PYTEST_TIER_MARK)" --ignore-glob="*_uno.py" --timeout=300 --timeout-method=thread $(PYTEST_XDIST) $(PYTEST_CI_DEBUG_FLAGS)
PYTEST_UNIT = PYTHONUNBUFFERED=1 $(NICE) "$(PYTHON)" -u -m pytest tests $(PYTEST_UNIT_FLAGS)

pytest: proxy-stubs
	@echo "=== pytest ==="
	$(PYTEST_UNIT)

# Same unit selection as make pytest. No fail-under gate: the HTML report is for finding gaps.
coverage: proxy-stubs
	@echo "=== pytest coverage ==="
	$(PYTEST_UNIT) --cov --cov-report=html --cov-report=term-missing:skip-covered
	@echo "HTML report: htmlcov/index.html"

# Unit pytest plus PR-tier UNO tests. Combined HTML is written once from the merged data.
# Data lives under build/ so a previous run cannot mix in; LibreOffice's Python must import coverage.
# COVERAGE_UNO_TIMEOUT is empty locally; CI sets timeout(1) so a hung UNO run still reaches finish.
COVERAGE_DATA ?= $(PROJECT_ROOT)/build/coverage-data
COVERAGE_UNO_WORKERS ?= 3
COVERAGE_UNO_TIMEOUT ?=
coverage-all: proxy-stubs _check-lo-python
	@echo "=== coverage-all (unit + PR-tier UNO) ==="
	@"$(PYTHON)" "$(SCRIPTS)/coverage_all.py" prepare --lo-python "$(LO_PYTHON)" --data-dir "$(COVERAGE_DATA)"
	@trap 'exit 130' INT; \
	unit_rc=0; uno_rc=0; \
	COVERAGE_FILE="$(COVERAGE_DATA)/.coverage.unit" $(PYTEST_UNIT) --cov --cov-report= || unit_rc=$$?; \
	$(COVERAGE_UNO_TIMEOUT) $(NICE) "$(PYTHON)" "$(SCRIPTS)/uno_parallel.py" --lo-python "$(LO_PYTHON)" --all --tier pr --workers "$(COVERAGE_UNO_WORKERS)" --coverage-dir "$(COVERAGE_DATA)" || uno_rc=$$?; \
	"$(PYTHON)" "$(SCRIPTS)/coverage_all.py" finish --data-dir "$(COVERAGE_DATA)" --workers "$(COVERAGE_UNO_WORKERS)" --unit-rc "$$unit_rc" --uno-rc "$$uno_rc"

# Isolated UNO runner for make test-bot (pool laptop path; skipped when absent).
UNO_PROBE ?= $(HOME)/Desktop/Python/wa-pipeline-scripts/uno-probe.sh

test-bot: PYTEST_TIER ?= pr
test-bot: proxy-stubs
	@echo "=== test-bot (incremental pytest) ==="
	@PYTHONUNBUFFERED=1 $(NICE) "$(PYTHON)" $(SCRIPTS)/test_incremental.py -- "$(PYTHON)" -u -m pytest $(PYTEST_UNIT_FLAGS); \
	rc=$$?; if [ $$rc -eq 10 ]; then $(MAKE) pytest PYTEST_TIER="$(PYTEST_TIER)"; rc=$$?; fi; \
	if [ $$rc -ne 0 ]; then exit $$rc; fi
	@echo "=== test-bot (branch UNO tests, isolated) ==="
	@UNO_PROBE="$(UNO_PROBE)" PYTHONUNBUFFERED=1 $(NICE) "$(PYTHON)" $(SCRIPTS)/test_bot_uno.py

# Dev-only OpenAI-compatible stub (not MCP: 18766, not 8765/18765). See docs/chat/rich-text-control-sidebar.md
mock-llm:
	$(PYTHON) scripts/mock_llm_server.py

# Optional native-runner selectors: packet letter (B/C/D/E/F/G/P), case id (f3a/p1), or test_* name.
FILTER ?=

# Fail before launching a doomed interpreter. The old silent venv fallback
# cost hours: macOS CI segfaulted in ~150ms with PYTHONUNBUFFERED=1 and no
# _progress() output because it crashed during import, not during tests.
# A non-empty path is not enough: brew-cask LibreOfficePython.framework
# python3 exists but cannot import officehelper without the Resources
# wrapper / URE_BOOTSTRAP (CI 33708366478). Probe both modules here.
_check-lo-python:
	@"$(PYTHON)" "$(SCRIPTS)/lo_paths.py" check-lo-python --python "$(LO_PYTHON)"

test-uno-full: proxy-stubs _check-lo-python
	@$(MAKE) -C "$(PROJECT_ROOT)" lo-kill
	# Release runs this from a /tmp tree with no .venv. The spill UNO test
	# needs the checkout interpreter (matplotlib); VIRTUAL_ENV is stripped below.
	$(NICE) "$(PYTHON)" "$(SCRIPTS)/lo_paths.py" run-lo-python --python "$(LO_PYTHON)" -- -u -m plugin.testing_runner $(FILTER); EXIT_CODE=$$?; $(MAKE) -C "$(PROJECT_ROOT)" lo-kill; exit $$EXIT_CODE

SHARD ?=
WORKERS ?=
TIER ?= all

# Run one CI shard split across isolated parallel LibreOffice workers (no lo-kill).
test-uno-shard: proxy-stubs _check-lo-python
	@if [ -z "$(strip $(SHARD))" ]; then echo "error: SHARD is required (e.g. make test-uno-shard SHARD=1 WORKERS=3 TIER=pr)" >&2; exit 2; fi
	$(NICE) "$(PYTHON)" "$(SCRIPTS)/uno_parallel.py" --lo-python "$(LO_PYTHON)" --shard "$(SHARD)" --tier "$(TIER)" $(if $(strip $(WORKERS)),--workers "$(WORKERS)")

# The nightly tier (docs/tests/ci-test-tiers.md) across parallel isolated LibreOffice workers.
# Explicit --workers 3 because the timeouts in .github/workflows/nightly-uno.yml assume 3 workers.
test-uno-nightly: proxy-stubs _check-lo-python
	$(NICE) "$(PYTHON)" "$(SCRIPTS)/uno_parallel.py" --lo-python "$(LO_PYTHON)" --all --tier nightly --workers 3

# Default CI skips the identity matrix; this target runs every Case.
test-roundtrip:
	WRITERAGENT_ROUNDTRIP_FULL=1 $(MAKE) test-uno-full FILTER=tests/writer/test_roundtrip_uno.py

# Other UNO suites using @roundtrip (test_roundtrip_uno.py runs separately in test-roundtrip so its
# unrecorded matrix duration does not skew packing). --tier all also covers @roundtrip tests marked nightly=True.
# Explicit --workers 3 because the timeouts in .github/workflows/nightly-uno.yml assume 3 workers.
ROUNDTRIP_SUITES = $(shell git grep --untracked -lw '^@roundtrip' -- 'tests/**/test_*_uno.py' ':!tests/writer/test_roundtrip_uno.py')
test-roundtrip-suites: proxy-stubs _check-lo-python
	$(if $(strip $(ROUNDTRIP_SUITES)),WRITERAGENT_ROUNDTRIP_FULL=1 $(NICE) "$(PYTHON)" "$(SCRIPTS)/uno_parallel.py" --lo-python "$(LO_PYTHON)" --tier all --workers 3 $(ROUNDTRIP_SUITES),$(error No @roundtrip test files found))

test-uno: proxy-stubs _check-lo-python
ifneq ($(strip $(FILTER)),)
	@$(MAKE) test-uno-full FILTER="$(FILTER)"
else
	@# No lo-kill: workers own isolated profiles; lo-kill would kill the user's LibreOffice.
	@uno_filter=$$("$(PYTHON)" $(SCRIPTS)/test_incremental.py --uno --print-filter); \
	rc=$$?; \
	if [ $$rc -eq 10 ]; then \
		$(NICE) "$(PYTHON)" "$(SCRIPTS)/uno_parallel.py" --lo-python "$(LO_PYTHON)" --all; \
	elif [ $$rc -ne 0 ]; then \
		exit $$rc; \
	elif [ -n "$$uno_filter" ]; then \
		$(NICE) "$(PYTHON)" "$(SCRIPTS)/uno_parallel.py" --lo-python "$(LO_PYTHON)" $$uno_filter; \
	fi
endif

# Same office process, N times: stress Draw factory-open / close (URP DisposedException flakes).
# FILTER defaults to the Draw native suite. PAIR=tree-math | dup-move expands --pair.
#   make test-uno-soak PAIR=tree-math REPEAT=50
#   make test-uno-soak FILTER="test_get_draw_tree test_insert_math_draw" REPEAT=50
# FILTER prefix-matches (test_get_draw_tree also selects the blank/label test). PAIR= is exact.
# See docs/framework/uno-test-lifecycle.md
REPEAT ?= 20
PAIR ?=
ifeq ($(PAIR),)
SOAK_FILTERS := $(or $(FILTER),test_draw_uno)
else
SOAK_FILTERS := --pair $(PAIR) $(FILTER)
endif
test-uno-soak: _check-lo-python
	@$(MAKE) -C "$(PROJECT_ROOT)" lo-kill
	$(NICE) "$(PYTHON)" "$(SCRIPTS)/lo_paths.py" run-lo-python --python "$(LO_PYTHON)" -- -u -m plugin.testing_runner --repeat $(REPEAT) $(SOAK_FILTERS); EXIT_CODE=$$?; $(MAKE) -C "$(PROJECT_ROOT)" lo-kill; exit $$EXIT_CODE

test-mock-sidebar: _check-lo-python
	@$(MAKE) -C "$(PROJECT_ROOT)" lo-kill
	$(NICE) "$(PYTHON)" "$(SCRIPTS)/lo_paths.py" run-lo-python --python "$(LO_PYTHON)" --set WRITERAGENT_UNO_TEST_TIMEOUT=120 -- -u -m plugin.testing_runner --user-profile $(FILTER); EXIT_CODE=$$?; $(MAKE) -C "$(PROJECT_ROOT)" lo-kill; exit $$EXIT_CODE

# Scripted product-video scenes (visible soffice, your profile). SCENE=scene3 re-runs one.
demo-video: _check-lo-python
	@$(MAKE) -C "$(PROJECT_ROOT)" lo-kill
	"$(PYTHON)" "$(SCRIPTS)/lo_paths.py" run-lo-python --python "$(LO_PYTHON)" --set WRITERAGENT_DEMO=1 --set WRITERAGENT_UNO_TEST_TIMEOUT=600 -- -u -m plugin.testing_runner --user-profile tests/demo/test_demo_video_uno.py $(if $(SCENE),test_$(SCENE)); EXIT_CODE=$$?; exit $$EXIT_CODE

# Cap xdist at 6 so subprocess-heavy compute_service / venv worker tests
# do not starve handshake timeouts on an 8-core box (PYTEST_WORKERS=auto).
test-run:
	@$(MAKE) pytest PYTEST_WORKERS=6
	@$(MAKE) test-uno-full

test-durations:
	$(PYTEST_UNIT) --durations=40

# Deep Hypothesis for make vhs / slowtests (serialization env kept as alias).
_VHS_EXTENSIVE = WRITERAGENT_VHS_EXTENSIVE=1 WRITERAGENT_SERIALIZATION_EXTENSIVE=1

slowtests:
	@echo "=== [1/2] Serialization contracts + extensive A/B fixtures ==="
	$(_VHS_EXTENSIVE) $(NICE) "$(PYTHON)" -m pytest \
		tests/scripting/test_serialization_verification.py \
		tests/scripting/test_serialization_ab.py -k "not hypothesis" -q
	@echo "=== [2/2] Hypothesis fuzz (vhs: serialization + FSM/MCP) ==="
	@$(MAKE) vhs

vhs:
	@echo "Running deep Hypothesis fuzz (serialization + FSM + Phase 8 + security/normalize)..."
	$(_VHS_EXTENSIVE) $(NICE) "$(PYTHON)" -m pytest \
		tests/scripting/test_serialization_ab.py \
		tests/chatbot/test_fsm_verification.py \
		tests/calc/python/test_formula_edit.py \
		tests/mcp_server/test_cors_verification.py \
		tests/writer/test_word_diff_split.py \
		tests/embeddings/test_embeddings_split_verification.py \
		tests/framework/test_stream_normalizer_verification.py \
		tests/framework/test_response_normalizers_verification.py \
		tests/scripting/test_scrub_env_verification.py \
		tests/scripting/test_payload_codec_policy_verification.py \
		tests/calc/test_address_utils_verification.py \
		tests/compute_service/test_parsers_verification.py \
		tests/compute_service/test_pass_orders.py \
		-k hypothesis -s --hypothesis-verbosity=verbose

compute-fuzz: MINUTES ?= 480
compute-fuzz: JOBS ?=
compute-fuzz: REPLAY ?=
compute-fuzz:
	$(NICE) "$(PYTHON)" $(SCRIPTS)/fuzz_orders.py compute \
		$(if $(strip $(REPLAY)),--replay "$(REPLAY)",--minutes "$(MINUTES)" $(if $(strip $(JOBS)),--jobs "$(JOBS)",))

chat-fuzz: manifest
chat-fuzz: MINUTES ?= 480
chat-fuzz: JOBS ?=
chat-fuzz: REPLAY ?=
chat-fuzz:
	$(NICE) "$(PYTHON)" $(SCRIPTS)/fuzz_orders.py chat \
		$(if $(strip $(REPLAY)),--replay "$(REPLAY)",--minutes "$(MINUTES)" $(if $(strip $(JOBS)),--jobs "$(JOBS)",))

sidebar-fuzz: MINUTES ?= 5
sidebar-fuzz: SEED ?=
sidebar-fuzz: REPLAY ?=
sidebar-fuzz:
	$(NICE) "$(PYTHON)" $(SCRIPTS)/sidebar_fuzz.py \
		--lo-python "$(LO_PYTHON)" \
		$(if $(strip $(REPLAY)),--replay "$(REPLAY)",--minutes "$(MINUTES)" $(if $(strip $(SEED)),--seed "$(SEED)",))

mcp-live-fuzz: MINUTES ?= 5
mcp-live-fuzz: SEED ?=
mcp-live-fuzz: REPLAY ?=
mcp-live-fuzz:
	$(NICE) "$(PYTHON)" $(SCRIPTS)/mcp_live_fuzz.py \
		--lo-python "$(LO_PYTHON)" \
		$(if $(strip $(REPLAY)),--replay "$(REPLAY)",--minutes "$(MINUTES)" $(if $(strip $(SEED)),--seed "$(SEED)",))

mcp-typing-check: APP ?=
mcp-typing-check: TOOL ?=
mcp-typing-check: MODE ?=
mcp-typing-check:
	$(NICE) "$(PYTHON)" $(SCRIPTS)/mcp_typing_check.py \
		--lo-python "$(LO_PYTHON)" --app "$(APP)" --tool "$(TOOL)" --mode "$(MODE)"

# Target-scoped so OUT_DIR stays unset for eval-ab, which treats a set OUT_DIR as an override.
compute-mix: SECONDS ?= 30
compute-mix: WORKBOOKS ?= 4
compute-mix: SEED ?= 7
compute-mix: OUT_DIR ?= build/compute-mix
compute-mix:
	$(NICE) "$(PYTHON)" -m tests.harness.compute_mix \
		--seconds "$(SECONDS)" --workbooks "$(WORKBOOKS)" --seed "$(SEED)" --rough --ocr --out "$(OUT_DIR)"

test-visible: _check-lo-python
	$(NICE) "$(PYTHON)" "$(SCRIPTS)/lo_paths.py" run-lo-python --python "$(LO_PYTHON)" -- -u -m plugin.testing_runner --visible test_charts_uno test_enhanced_charts_uno test_document_research_grep_uno test_rich_html_uno; EXIT_CODE=$$?; $(MAKE) -C "$(PROJECT_ROOT)" lo-kill; exit $$EXIT_CODE

lo-test-threadguard:
	WRITERAGENT_UNO_THREAD_GUARD=1 $(MAKE) test-uno-full

lo-test-threadguard-visible: _check-lo-python
	$(NICE) "$(PYTHON)" "$(SCRIPTS)/lo_paths.py" run-lo-python --python "$(LO_PYTHON)" --set WRITERAGENT_UNO_THREAD_GUARD=1 -- -u -m plugin.testing_runner --visible test_charts_uno test_enhanced_charts_uno test_document_research_grep_uno test_rich_html_uno; EXIT_CODE=$$?; $(MAKE) -C "$(PROJECT_ROOT)" lo-kill; exit $$EXIT_CODE

build/uno_thread_safety.yml: $(OPENGREP_DIR)/uno_thread_safety.yml scripts/thread_safety_roots.py
	"$(PYTHON)" -c "from pathlib import Path; from scripts.thread_safety_roots import write_opengrep_rules; write_opengrep_rules(Path('$<'), Path('$@'))"

opengrep-lint: build/uno_thread_safety.yml
	@test -x "$(OPENGREP)" || (echo "opengrep not found — run: make opengrep-install" && exit 1)
	@test -f $(OPENGREP_DIR)/third_party/SOURCES.json || (echo "vendored Opengrep rules missing — run: make opengrep-rules-sync" && exit 1)
	@$(TYPECHECK_NICE) "$(PYTHON)" $(SCRIPTS)/run_timed.py opengrep env SEMGREP_SEND_METRICS=off "$(OPENGREP)" scan $(OPENGREP_SCAN_FLAGS) $(foreach c,$(OPENGREP_CONFIGS),-c $(c)) plugin

opengrep-lint-incr: build/uno_thread_safety.yml
	@test -x "$(OPENGREP)" || (echo "opengrep not found — run: make opengrep-install" && exit 1)
	@test -f $(OPENGREP_DIR)/third_party/SOURCES.json || (echo "vendored Opengrep rules missing — run: make opengrep-rules-sync" && exit 1)
	@$(TYPECHECK_NICE) "$(PYTHON)" $(SCRIPTS)/run_timed.py opengrep "$(PYTHON)" $(SCRIPTS)/typecheck_incremental.py --tool opengrep --root plugin $(OPENGREP_EXCLUDES) --config-path $(OPENGREP_DIR) --config-path scripts/thread_safety_roots.py -- env SEMGREP_SEND_METRICS=off "$(OPENGREP)" scan $(OPENGREP_SCAN_FLAGS) $(foreach c,$(OPENGREP_CONFIGS),-c $(c)); \
	rc=$$?; if [ $$rc -eq 10 ]; then $(MAKE) opengrep-lint; else exit $$rc; fi

thread-safety-lint:
	$(TYPECHECK_NICE) "$(PYTHON)" scripts/lint_thread_safety.py plugin
	$(TYPECHECK_NICE) "$(PYTHON)" scripts/analyze_thread_deadlocks.py plugin

uno-thread-lint: opengrep-lint thread-safety-lint

opengrep-lint-advisory: build/uno_thread_safety.yml
	@test -x "$(OPENGREP)" || (echo "opengrep not found — run: make opengrep-install" && exit 1)
	@test -f $(OPENGREP_DIR)/third_party/SOURCES.json || (echo "vendored Opengrep rules missing — run: make opengrep-rules-sync" && exit 1)
	$(OPENGREP_ENV) $(TYPECHECK_NICE) "$(OPENGREP)" scan --severity WARNING --taint-intrafile $(OPENGREP_EXCLUDES) $(foreach c,$(OPENGREP_CONFIGS),-c $(c)) plugin

uno-thread-lint-advisory: opengrep-lint-advisory

opengrep-rules-sync:
	bash $(SCRIPTS)/sync-opengrep-rules.sh

opengrep-rules-audit:
	@test -x "$(OPENGREP)" || (echo "opengrep not found — run: make opengrep-install" && exit 1)
	$(OPENGREP_ENV) $(TYPECHECK_NICE) "$(OPENGREP)" scan --config p/python $(OPENGREP_EXCLUDES) plugin

opengrep-install:
	"$(PYTHON)" "$(SCRIPTS)/install_opengrep.py"

# Excel Python-in-Excel sample round-trip (Excel → DAG → Excel).
# Skips cleanly when PythonExcelSamples/ has no .xlsx (nested demos checkout optional).
excel-py-roundtrip:
	@if ! ls PythonExcelSamples/*.xlsx >/dev/null 2>&1; then \
		echo "excel-py-roundtrip: no PythonExcelSamples/*.xlsx — skipped"; \
	else \
		$(NICE) "$(PYTHON)" scripts/roundtrip_excel_py_samples.py --samples PythonExcelSamples --out build/excel_py_roundtrip; \
	fi

# Incremental typecheck + incremental pytest + incremental UNO tests (for humans and single users).
test: proxy-stubs
	@echo "=== make test: typecheck ==="
	@$(MAKE) typecheck
	@echo "=== make test: incremental pytest + incremental LibreOffice ==="
	@$(MAKE) test-bot PYTEST_WORKERS=6
ifneq ($(SKIP_UNO),1)
	@$(MAKE) test-uno
endif

# SKIP_UNO=1: typecheck + pytest + excel-py-roundtrip only.
test-full: proxy-stubs
	@echo "=== make test-full: typecheck ==="
	@$(MAKE) typecheck
	@echo "=== make test-full: pytest + LibreOffice ==="
	@$(MAKE) pytest PYTEST_WORKERS=6
ifneq ($(SKIP_UNO),1)
	@$(MAKE) test-uno-full
endif
	@$(MAKE) excel-py-roundtrip

CROSSHAIR_MODULE = plugin/scripting/payload_codec.py

verify:
	@echo "=== Running All Formal Verification Unit Tests ==="
	$(NICE) "$(PYTHON)" -m pytest tests/ -k "verification" -m "not slow" -q

install-fizzbee:
	"$(PYTHON)" scripts/install_fizzbee.py --install

check-fizzbee:
	@if command -v fizz >/dev/null 2>&1 || command -v fizzbee >/dev/null 2>&1 || [ -x .venv/bin/fizz ] || [ -x .venv/bin/fizzbee ]; then \
		echo "=== Checking FizzBee Formal Models ==="; \
		FB=$$(command -v fizz || command -v fizzbee || echo ".venv/bin/fizz"); \
		if [ ! -x "$$FB" ]; then FB=".venv/bin/fizzbee"; fi; \
		ok=0; \
		for spec in tests/mcp_server/fizzbee/writer_mcp_protocol.fizz tests/mcp_server/fizzbee/writer_tools_model.fizz tests/mcp_server/fizzbee/calc_tools_model.fizz; do \
			echo "--- $$spec ---"; \
			if ! $(NICE) $$FB "$$spec" | tee /dev/stderr | grep -q "PASSED: Model checker completed successfully"; then \
				echo "FAILED: $$spec"; ok=1; \
			fi; \
		done; \
		exit $$ok; \
	else \
		echo "FizzBee is not installed. Run 'make install-fizzbee' or check docs/tests/fizzbee-testing.md."; \
		"$(PYTHON)" scripts/install_fizzbee.py --check; \
	fi

# CrossHair on entire module files (correctness over speed; see docs/framework-formal-verification.md)
# Use stream.py `run` (not a shell pipe) so engine crashes and exit codes are classified + summarized.
crosshair-check:
	$(NICE) "$(PYTHON)" scripts/crosshair_stream.py run check -- -v --report_all $(CROSSHAIR_MODULE)

crosshair-cover:
	$(NICE) "$(PYTHON)" scripts/crosshair_stream.py run cover -- -v $(CROSSHAIR_MODULE)

# Every plugin file with @deal. (deal contracts only). Not part of make test.
# Regular: 25 uninteresting iters + 5s per condition + 120s module wall. Medium: 75 iters + 20s + 600s wall. Deep: 200 iters, no timeout/wall.
# Regular payload_codec only: 5 / 5s (module_check_bounds / module_cover_bounds).
# START_AT=N (optional, 1-based) resumes from module N: make crosshair-check-all-deep START_AT=42
START_AT ?=
START_AT_FLAG := $(if $(START_AT),--start-at $(START_AT),)

crosshair-check-all:
	$(NICE) "$(PYTHON)" scripts/crosshair_check_all.py $(START_AT_FLAG)

crosshair-check-all-medium:
	$(NICE) "$(PYTHON)" scripts/crosshair_check_all.py --medium $(START_AT_FLAG)

crosshair-check-all-deep:
	$(NICE) "$(PYTHON)" scripts/crosshair_check_all.py --deep $(START_AT_FLAG)

# Cover (example synthesis) on the same @deal. set / skip list. Not part of make test.
crosshair-cover-all:
	$(NICE) "$(PYTHON)" scripts/crosshair_cover_all.py $(START_AT_FLAG)

crosshair-cover-all-medium:
	$(NICE) "$(PYTHON)" scripts/crosshair_cover_all.py --medium $(START_AT_FLAG)

crosshair-cover-all-deep:
	$(NICE) "$(PYTHON)" scripts/crosshair_cover_all.py --deep $(START_AT_FLAG)

# ── Benchmarks (scripts/prompt_optimization) ─────────────────────────────────

PO_EVAL_REQ := scripts/prompt_optimization/requirements.txt
EVAL_ARGS ?=

eval-deps:
	uv pip install -r $(PO_EVAL_REQ)

eval-ab:
	"$(PYTHON)" scripts/generate_manifest.py
	"$(PYTHON)" scripts/prompt_optimization/eval_ab.py \
		$(if $(strip $(SUITE)),--suite "$(SUITE)",) \
		$(if $(strip $(MODELS)),--models "$(MODELS)",) \
		$(if $(strip $(REPEATS)),--repeats "$(REPEATS)",) \
		$(if $(strip $(TASKS)),--tasks "$(TASKS)",) \
		$(if $(strip $(OUT_DIR)),--out-dir "$(OUT_DIR)",)

run_eval:
	"$(PYTHON)" scripts/benchmark.py $(EVAL_ARGS)

run_eval-smoke:
	$(MAKE) run_eval EVAL_ARGS="--models openai/gpt-oss-120b:nitro -n 1 -j 1"

run_eval-lo-scripted:
	"$(PYTHON)" scripts/prompt_optimization/run_eval.py --backend lo --student scripted --no-bust-cache -v

# ── POC extension ───────────────────────────────────────────────────────────

set-config:
	@echo "Usage: make deploy WRITERAGENT_SET_CONFIG=\"mcp.port=9000,mcp.host=0.0.0.0\""
	@echo ""
	@echo "Available config keys (module.key = default):"
	@"$(PYTHON)" -c "from plugin._manifest import MODULES; \
	[print('  %s.%s = %s' % (m['name'], k, v.get('default',''))) \
	 for m in MODULES for k,v in m.get('config',{}).items()]"

poc-build:
	@$(MKDIR) build
	cd poc-ext && zip -r ../build/poc-ext.oxt . -x '*.pyc' '__pycache__/*'
	@echo "Built build/poc-ext.oxt"

poc-install: poc-build
	-$(UNOPKG) remove org.extension.poc 2>/dev/null
	sleep 2
	$(UNOPKG) add build/poc-ext.oxt
	@echo "POC installed"

poc-uninstall:
	-$(UNOPKG) remove org.extension.poc 2>/dev/null
	@echo "POC removed"

poc-log:
	@cat $(HOME_DIR)/poc-ext.log 2>/dev/null || echo "No poc-ext.log"

poc-log-tail:
	@tail -f $(HOME_DIR)/poc-ext.log

poc-deploy: poc-install
	$(MAKE) lo-kill
	@sleep 3
	@rm -f "$(LO_CONF)/.lock" "$(LO_CONF)/user/.lock"
	@rm -f $(HOME_DIR)/poc-ext.log
	$(MAKE) lo-start
	@echo "Waiting for LO..."
	@sleep 10
	@$(MAKE) poc-log

ty: manifest ty-run
mypy: manifest mypy-run
basedpyright: manifest basedpyright-run
pyrefly: manifest pyrefly-run

ty-run: ensure-uno
	@$(TYPECHECK_NICE) "$(PYTHON)" $(SCRIPTS)/run_timed.py ty "$(PYTHON)" -m ty check --exclude plugin/lib/

mypy-run: ensure-uno
	@$(TYPECHECK_NICE) "$(PYTHON)" $(SCRIPTS)/run_timed.py mypy "$(PYTHON)" -m mypy

mypy-incr-run: ensure-uno
	@$(TYPECHECK_NICE) "$(PYTHON)" $(SCRIPTS)/run_timed.py mypy "$(PYTHON)" $(SCRIPTS)/typecheck_incremental.py --tool mypy --config-path pyproject.toml -- "$(PYTHON)" -m mypy; \
	rc=$$?; if [ $$rc -eq 10 ]; then $(MAKE) mypy-run; else exit $$rc; fi

# Future task: try enabling `reportMissingTypeArgument = true` in pyproject.toml to enforce generic type parameters (dict[str, Any], list[str])
basedpyright-run: ensure-uno
	@$(TYPECHECK_NICE) "$(PYTHON)" $(SCRIPTS)/run_timed.py basedpyright "$(PYTHON)" -m basedpyright

basedpyright-incr-run: ensure-uno
	@$(TYPECHECK_NICE) "$(PYTHON)" $(SCRIPTS)/run_timed.py basedpyright "$(PYTHON)" $(SCRIPTS)/typecheck_incremental.py --tool basedpyright --config-path pyproject.toml -- "$(PYTHON)" -m basedpyright; \
	rc=$$?; if [ $$rc -eq 10 ]; then $(MAKE) basedpyright-run; else exit $$rc; fi

basedpyright-full-run: ensure-uno
	@test -f pyrightconfig.full.json || (echo "pyrightconfig.full.json missing — without -p config basedpyright scans .venv and hangs" && exit 1)
	@$(TYPECHECK_NICE) "$(PYTHON)" $(SCRIPTS)/run_timed.py basedpyright-full "$(PYTHON)" -m basedpyright -p pyrightconfig.full.json

pyrefly-run: ensure-uno
	@$(TYPECHECK_NICE) "$(PYTHON)" $(SCRIPTS)/run_timed.py pyrefly "$(PYTHON)" -m pyrefly check

bandit:
	@$(TYPECHECK_NICE) "$(PYTHON)" $(SCRIPTS)/run_timed.py bandit "$(PYTHON)" -m bandit -r plugin -c pyproject.toml --severity-level medium

bandit-incr:
	@$(TYPECHECK_NICE) "$(PYTHON)" $(SCRIPTS)/run_timed.py bandit "$(PYTHON)" $(SCRIPTS)/typecheck_incremental.py --tool bandit --root plugin --config-path pyproject.toml -- "$(PYTHON)" -m bandit -c pyproject.toml --severity-level medium; \
	rc=$$?; if [ $$rc -eq 10 ]; then $(MAKE) bandit; else exit $$rc; fi

# Cross-file / AI-agent SAST (part of make typecheck-full; not build or default typecheck).
# Wrapper disables reviewed FP rules; see scripts/run_pyspector.py.
# PyPI has no CPython 3.13 Windows wheel, so uv sync does not install pyspector
# there. Skip on Windows instead of failing typecheck; Linux and macOS still fail if missing.
# pyspector scan accepts a single PATH; above 5 changed files, fall back to full scan for cross-file analysis.
ifeq ($(OS),Windows_NT)
pyspector:
	@if "$(PYTHON)" -c "import pyspector" >/dev/null 2>&1; then \
		"$(PYTHON)" $(SCRIPTS)/run_timed.py pyspector "$(PYTHON)" $(SCRIPTS)/run_pyspector.py scan plugin --ai -c pyspector.toml --msg=False; \
	else \
		echo "pyspector not installed — skipped"; \
	fi

pyspector-incr:
	@if "$(PYTHON)" -c "import pyspector" >/dev/null 2>&1; then \
		"$(PYTHON)" $(SCRIPTS)/run_timed.py pyspector "$(PYTHON)" $(SCRIPTS)/typecheck_incremental.py --tool pyspector --root plugin --config-path pyspector.toml --config-path scripts/run_pyspector.py --config-path scripts/pyspector_semgrep_adapter.py --config-path $(OPENGREP_DIR) --max-files 5 -- "$(PYTHON)" $(SCRIPTS)/run_pyspector.py scan {target} --ai -c pyspector.toml --msg=False; \
		rc=$$?; if [ $$rc -eq 10 ]; then $(MAKE) pyspector; else exit $$rc; fi; \
	else \
		echo "pyspector not installed — skipped"; \
	fi

pyspector-report:
	@if "$(PYTHON)" -c "import pyspector" >/dev/null 2>&1; then \
		$(MKDIR) build; \
		"$(PYTHON)" $(SCRIPTS)/run_pyspector.py scan plugin --ai -c pyspector.toml --msg=False -f json -o build/pyspector-report.json; \
	else \
		echo "pyspector not installed — skipped"; \
	fi
else
pyspector:
	@"$(PYTHON)" -c "import pyspector" 2>/dev/null || (echo "pyspector not found — run: uv sync" && exit 1)
	@$(TYPECHECK_NICE) "$(PYTHON)" $(SCRIPTS)/run_timed.py pyspector "$(PYTHON)" $(SCRIPTS)/run_pyspector.py scan plugin --ai -c pyspector.toml --msg=False

pyspector-incr:
	@"$(PYTHON)" -c "import pyspector" 2>/dev/null || (echo "pyspector not found — run: uv sync" && exit 1)
	@$(TYPECHECK_NICE) "$(PYTHON)" $(SCRIPTS)/run_timed.py pyspector "$(PYTHON)" $(SCRIPTS)/typecheck_incremental.py --tool pyspector --root plugin --config-path pyspector.toml --config-path scripts/run_pyspector.py --config-path scripts/pyspector_semgrep_adapter.py --config-path $(OPENGREP_DIR) --max-files 5 -- "$(PYTHON)" $(SCRIPTS)/run_pyspector.py scan {target} --ai -c pyspector.toml --msg=False; \
	rc=$$?; if [ $$rc -eq 10 ]; then $(MAKE) pyspector; else exit $$rc; fi

pyspector-report:
	@"$(PYTHON)" -c "import pyspector" 2>/dev/null || (echo "pyspector not found — run: uv sync" && exit 1)
	@$(MKDIR) build
	$(TYPECHECK_NICE) "$(PYTHON)" $(SCRIPTS)/run_pyspector.py scan plugin --ai -c pyspector.toml --msg=False -f json -o build/pyspector-report.json
endif

# Dead code analysis with repo whitelist
vulture:
	@if command -v vulture >/dev/null 2>&1; then \
		$(TYPECHECK_NICE) vulture; \
	elif command -v uv >/dev/null 2>&1; then \
		$(TYPECHECK_NICE) uv run --with vulture vulture; \
	else \
		$(TYPECHECK_NICE) "$(PYTHON)" -m vulture; \
	fi

# demos/ is never in the ruff gate (local packs only).
RUFF_PATHS := plugin tests scripts compute_service

ruff:
	$(TYPECHECK_NICE) "$(PYTHON)" -m ruff check $(RUFF_PATHS)

ruff-fix:
	$(TYPECHECK_NICE) "$(PYTHON)" -m ruff check $(RUFF_PATHS) --fix

# Bare `_` is gettext's name; throwaway bindings must use `_unused` (AGENTS.md, Translations).
bare-underscore-check:
	$(TYPECHECK_NICE) "$(PYTHON)" $(SCRIPTS)/fix_bare_underscore_throwaways.py --check

# Build gate: auto-fix then verify (standalone `make ruff` remains check-only).
ruff-for-build: ruff-fix ruff

ruff-format-check:
	$(TYPECHECK_NICE) "$(PYTHON)" -m ruff format --check plugin

# Grammar proofreader: formatting this file only is faster than `ruff format plugin`.
ruff-format-grammar:
	$(TYPECHECK_NICE) "$(PYTHON)" -m ruff format plugin/writer/locale/ai_grammar_proofreader.py
