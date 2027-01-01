# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Harper grammar: persistent harper-ls LSP client for in-process linting.

Runs in-process on LibreOffice's grammar / linguistic threads (not the warm venv
worker / trusted RPC path used by LanguageTool and Vale).
"""

from __future__ import annotations

import collections
import enum
import logging
import os
import queue
import re
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, cast

if TYPE_CHECKING:
    from collections.abc import Callable

from plugin.framework import vcl_pumping, worker_pool
from plugin.framework.managed_subprocess import ManagedSubprocess
from plugin.framework.errors import best_effort
from plugin.framework.i18n import _
from plugin.framework.queue_executor import main
from plugin.framework.quit_hooks import register_quit_hook
from plugin.framework.deadline_thread import DeadlineThread
from plugin.scripting.sandbox import wrap_command_for_sandbox

from plugin.contrib.lsp import json_rpc_framing
from plugin.contrib.lsp.position_codec import ClientPosition, PositionCodec
from plugin.writer.locale import grammar_settings
from plugin.writer.locale.grammar_obs import get_grammar_status, grammar_obs
from plugin.writer.locale.grammar_persistence import grammar_registry
from plugin.writer.locale.harper_binary import emit_progress, get_harper_binary
from plugin.framework.grammar_rule_ids import HARPER_RULE_PREFIX, make_rule_identifier, normalize_detected_bcp47

log = logging.getLogger("writeragent.grammar")

_JSONRPC = "2.0"

_LINT_BUDGET_SEC = 15.0
_DIALOG_LINT_BUDGET_SEC: float = 2.0
_INIT_BUDGET_SEC = 5.0
_UI_STATE_LOCK_WAIT_SEC: float = 0.05
_SHUTDOWN_LOCK_WAIT_SEC: float = 1.0
# Cancel is polled on this cadence so linguistic wait timeouts release
# runtime.lock instead of blocking the next Harper caller for 15 seconds.
_HARPER_CANCEL_POLL_SEC = 0.25
_HARPER_CANCEL_JOIN_SEC = 1.0
# close() unblocks read(); the reader should exit well inside this.
_STDOUT_READER_JOIN_SEC = 0.5

_LSP_POSITION_CODEC = PositionCodec("utf-16")


def _lsp_notification(method: str, params: dict[str, Any] | None) -> dict[str, Any]:
    return {"jsonrpc": _JSONRPC, "method": method, "params": params}


def _lsp_request(req_id: int, method: str, params: dict[str, Any] | None) -> dict[str, Any]:
    return {"jsonrpc": _JSONRPC, "id": req_id, "method": method, "params": params}


def _lsp_response(req_id: int, result: Any) -> dict[str, Any]:
    return {"jsonrpc": _JSONRPC, "id": req_id, "result": result}


def _deadline_remaining(deadline: float) -> float:
    return max(0.0, deadline - time.monotonic())


# Locale for warmup paths that run before any paragraph's CharLocale is known.
_DEFAULT_BCP47 = "en-US"

# XCU Locales order: en-US en-GB en-AU en-CA en-IN
HARPER_DIALECTS: dict[str, str] = {
    "en-US": "American",
    "en-GB": "British",
    "en-AU": "Australian",
    "en-CA": "Canadian",
    "en-IN": "Indian",
}

HARPER_LOCALE_TAGS: tuple[str, ...] = tuple(HARPER_DIALECTS)

# Harper's spelling rule. LibreHarper's proofreader leaves its findings out for a locale that has a
# spell checker in LibreOffice (Hunspell or harper_spellchecker.py), so Writer does not underline a
# misspelling twice.
SPELL_RULE = "SpellCheck"
_LO_SPELLCHECKER_TTL_SEC = 10.0
_lo_spellchecker_lock = threading.Lock()
_lo_spellchecker_tags: frozenset[str] = frozenset()
_lo_spellchecker_checked_at: float | None = None


def normalize_harper_locale_to_bcp47(a_locale: Any) -> str | None:
    """Preserve the regional English dialects understood by Harper."""
    if a_locale is None:
        return None
    language = a_locale.Language.strip()
    country = a_locale.Country.strip()
    tag = language
    # Explicit Country wins over a plain Language; a Language that already
    # carries a region ("en-GB", "en_GB") keeps it; normalize splits and
    # upper-cases either form.
    if country and language and "-" not in language and "_" not in language:
        tag = f"{language}-{country}"
    normalized = normalize_detected_bcp47(tag)
    return normalized if normalized in HARPER_LOCALE_TAGS else None


def _harper_lsp_settings(bcp47: str, user_config_dir: str) -> dict[str, Any]:
    dialect = HARPER_DIALECTS.get(bcp47, "American")
    settings: dict[str, Any] = {"dialect": dialect}
    if user_config_dir:
        settings["userDictPath"] = str(Path(user_config_dir) / "harper-dictionary.txt")
    return {"harper-ls": settings}


def refresh_lo_spellchecker_tags(ctx: Any) -> frozenset[str]:
    """Harper locales that have a LibreOffice spell checker configured (cached briefly).

    Reads the Linguistic settings (Tools > Options > Language Settings > Writing Aids), so
    turning a spell checker on or off for a language takes effect within
    ``_LO_SPELLCHECKER_TTL_SEC``. On error the previous answer stays.
    """
    global _lo_spellchecker_tags, _lo_spellchecker_checked_at
    now = time.monotonic()
    with _lo_spellchecker_lock:
        if _lo_spellchecker_checked_at is not None and now - _lo_spellchecker_checked_at < _LO_SPELLCHECKER_TTL_SEC:
            return _lo_spellchecker_tags
        _lo_spellchecker_checked_at = now
        try:
            from plugin.writer.locale.grammar_proofread_locale import uno_locales_for_tags

            lsm = ctx.ServiceManager.createInstanceWithContext("com.sun.star.linguistic2.LinguServiceManager", ctx)
            _lo_spellchecker_tags = frozenset(tag for tag, loc in zip(HARPER_LOCALE_TAGS, uno_locales_for_tags(HARPER_LOCALE_TAGS)) if lsm.getConfiguredServices("com.sun.star.linguistic2.SpellChecker", loc))
        except Exception as e:
            log.warning("[harper] spell checker lookup failed, keeping %s: %s", sorted(_lo_spellchecker_tags), e)
        return _lo_spellchecker_tags


_HARPER_FAIL_COOLDOWN_SEC = 30.0
_MAX_LINT_FAILURES = 3
# Writer marks a paragraph checked after doProofreading returns empty
# (GrammarCheckingIterator::ProcessResult, linguistic/source/gciterator.cxx;
# SwXFlatParagraph::setChecked, sw/source/core/unocore/unoflatpara.cxx).
# PROOFREAD_AGAIN during that walk is overwritten, so a miss waits this long
# after the last None before asking Writer to walk again.
_HARPER_PROOFREAD_AGAIN_DELAY_SEC = 2.0


def _exception_chain(exc: BaseException) -> list[BaseException]:
    """Walk ``exc``, its causes, and URLError.reason so a wrapped download error still classifies."""
    seen: set[int] = set()
    chain: list[BaseException] = []
    pending: list[BaseException] = [exc]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        chain.append(current)
        reason = getattr(current, "reason", None)
        if isinstance(reason, BaseException):
            pending.append(reason)
        nxt = current.__cause__ or current.__context__
        if nxt is not None:
            pending.append(nxt)
    return chain


def harper_start_failure_message(exc: BaseException, *, download: bool) -> str:
    """Short user-facing reason when harper-ls could not be fetched or started."""
    if not download:
        return _("couldn't start the grammar checker. It tries again while you write.")
    chain = _exception_chain(exc)
    texts = " ".join(str(item) for item in chain).lower()
    codes = {getattr(item, "code", None) for item in chain}
    if 407 in codes or "proxy" in texts:
        return _("couldn't download the grammar checker (proxy). It tries again while you write.")
    if 429 in codes or "rate limit" in texts:
        return _("couldn't download the grammar checker (GitHub request limit). It tries again while you write.")
    # A certificate failure is wrapped in URLError; HTTPError is a URLError subclass.
    # Check both before URLError so those failures keep the generic download sentence.
    if any(isinstance(item, (ssl.SSLError, urllib.error.HTTPError)) for item in chain):
        return _("couldn't download the grammar checker. It tries again while you write.")
    if any(
        isinstance(item, (TimeoutError, ConnectionError, socket.gaierror, urllib.error.URLError))
        for item in chain
    ):
        return _("couldn't download the grammar checker (no connection). It tries again while you write.")
    return _("couldn't download the grammar checker. It tries again while you write.")


class HarperRuntimeState(enum.Enum):
    IDLE = "idle"
    RESOLVING = "resolving"
    READY = "ready"
    FAILED = "failed"


class HarperLockTimeoutError(TimeoutError):
    """Acquiring runtime.lock exceeded the available deadline or budget."""


class HarperSuggestionsError(RuntimeError):
    """The suggestion fetch failed after Harper published its diagnostics."""

    results: list[Any]

    def __init__(self, results: list[Any]) -> None:
        super().__init__("harper-ls suggestion fetch failed")
        self.results = results


class HarperRuntime:
    """Encapsulates in-process harper-ls client state and concurrency controls.

    One LSP client per binary path. Lock serializes brief client critical
    sections (cache/state + ``client.lint`` on the worker). Never hold it
    across ``process_events_to_idle`` or a long LSP wait on the linguistic
    thread: PE2I can re-enter ``doProofreading`` and a non-reentrant mutex
    would deadlock.
    """

    lock: threading.Lock
    clients: dict[str, HarperLSClient]
    state: HarperRuntimeState
    failed_at: float
    linting_client: HarperLSClient | None
    failed_lints: collections.Counter[str]
    start_failure_message: str
    start_failure_shown: bool
    start_failures: int
    last_none_at: float | None
    _miss_lock: threading.Lock
    _proofread_timer: DeadlineThread | None

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.clients = {}
        self.state = HarperRuntimeState.IDLE
        self.failed_at = 0.0
        self.linting_client = None
        self.failed_lints = collections.Counter()
        self.start_failure_message = ""
        self.start_failure_shown = False
        self.start_failures = 0
        self.last_none_at = None
        # A lint worker can hold lock for up to 15 s; note_missed_lint runs on Writer's
        # proofreading thread, or on the UI thread for the spelling dialog, so it must not wait.
        self._miss_lock = threading.Lock()
        self._proofread_timer = None

    def shutdown(self) -> None:
        """Close every cached harper-ls client.

        Runs as a quit hook on the UI thread (Desktop::terminate has already
        closed every frame, so no new doProofreading can start a lint) and from
        the pytest teardown fixture. A ``harper_try_lint`` already in flight
        can re-ensure after this hook, and that child ends on stdin EOF as
        before. A lint worker may hold ``lock`` across ``client.lint`` and can
        be blocked in pipe I/O, so this acquire is timed. On timeout the holder
        is ``lint_now`` with ``linting_client`` set: closing that client
        aborts its pipe I/O, ``lint`` raises and ``lint_now`` releases the lock
        on its own. Nothing is written to ``clients`` or ``state`` on that path;
        the holder keeps what it set.
        """
        self.stop_proofread_timer()
        if not self.lock.acquire(timeout=_SHUTDOWN_LOCK_WAIT_SEC):
            self.abort_lint()
            return
        try:
            clients = list(self.clients.values())
            self.clients.clear()
            self.failed_lints.clear()
            self.state = HarperRuntimeState.IDLE
            self.failed_at = 0.0
            self.start_failure_message = ""
            self.start_failure_shown = False
            self.start_failures = 0
        finally:
            self.lock.release()
        for client in clients:
            client.close()

    def _acquire_state_lock(self) -> bool:
        # The lint worker holds this lock across client.lint (and _initialize / close).
        # On the UI thread an untimed wait sits under SolarMutex after wait_while_pumping
        # has returned, so the spelling dialog would freeze until the walk released.
        # A timed acquire on the main thread keeps the dialog responsive; a missed
        # acquire writes nothing and the holder keeps the state it already set.
        if main.is_current():
            return self.lock.acquire(timeout=_UI_STATE_LOCK_WAIT_SEC)
        self.lock.acquire()
        return True

    def is_ready(self) -> bool:
        """True when harper-ls is in-process and the runtime state is READY."""
        if not self._acquire_state_lock():
            return False
        try:
            return self.state is HarperRuntimeState.READY and any(c.is_alive() for c in self.clients.values())
        finally:
            self.lock.release()

    def start_failed(self) -> bool:
        """True when the last harper-ls fetch/start failed and the retry pause is in effect or waiting."""
        if not self._acquire_state_lock():
            return False
        try:
            return self.state is HarperRuntimeState.FAILED
        finally:
            self.lock.release()

    def note_start_failure_shown(self) -> None:
        """Record that the current start-failure line reached a window."""
        if not self._acquire_state_lock():
            return
        try:
            if self.state is HarperRuntimeState.FAILED:
                self.start_failure_shown = True
        finally:
            self.lock.release()

    def show_start_failure_once(self) -> None:
        """Paint the last start failure once per failed try; later keystrokes stay quiet."""
        if not self._acquire_state_lock():
            return
        try:
            if self.state is not HarperRuntimeState.FAILED or self.start_failure_shown:
                return
            message = self.start_failure_message
            self.start_failure_shown = True
        finally:
            self.lock.release()
        get_grammar_status().start_failed(message)

    def mark_idle(self) -> None:
        if not self._acquire_state_lock():
            log.debug("[harper] State lock busy; skipped setting IDLE on main thread")
            return
        try:
            self.state = HarperRuntimeState.IDLE
        finally:
            self.lock.release()

    def install_client(
        self,
        binary_path: str,
        user_config_dir: str,
        bcp47: str,
        heartbeat_fn: Callable[[dict[str, str]], None] | None = None,
    ) -> HarperLSClient:
        """Construct a client outside self.lock and compare-and-swap under the lock.

        HarperLSClient does Popen plus LSP initialize (up to _INIT_BUDGET_SEC).
        Running construction outside the lock prevents blocking callers, while
        the compare-and-swap under the lock keeps two concurrent ensure_body calls
        from both leaving a live process installed.
        """
        built = HarperLSClient(
            binary_path,
            user_config_dir=user_config_dir,
            bcp47=bcp47,
            heartbeat_fn=heartbeat_fn,
        )
        with self.lock:
            current = self.clients.get(binary_path)
            if current is not None and current.is_alive():
                built.close()
                if heartbeat_fn is not None:
                    current.heartbeat_fn = heartbeat_fn
                return current
            if current is not None:
                current.close()
            self.clients[binary_path] = built
            return built

    def ensure_body(self, user_config_dir: str, bcp47: str) -> None:
        download = False
        try:
            def _on_progress(payload: dict[str, str]) -> None:
                message = str(payload.get("message") or "").strip()
                if message:
                    get_grammar_status().request("Harper", result=message)

            try:
                harper_bin = get_harper_binary(user_config_dir, heartbeat_fn=_on_progress)
            except Exception:
                download = True
                raise
            dead_to_close: HarperLSClient | None = None
            with self.lock:
                cached = self.clients.get(harper_bin)
                if cached is not None and cached.is_alive():
                    self.state = HarperRuntimeState.READY
                    self.start_failures = 0
                    client = cached
                else:
                    if cached is not None:
                        # Drop dead client so ensure does not keep returning an exited process and stay silent until restart.
                        del self.clients[harper_bin]
                        dead_to_close = cached
                    client = None
            if dead_to_close is not None:
                dead_to_close.close()
            if client is None:
                client = self.install_client(harper_bin, user_config_dir, bcp47, heartbeat_fn=_on_progress)
                if not client.is_alive():
                    raise RuntimeError("harper-ls process not running after start")
                with self.lock:
                    self.state = HarperRuntimeState.READY
                    self.start_failures = 0
            get_grammar_status().ready("Harper", result=_("Harper ready"))
            self.schedule_proofread_after_ready()
        except Exception as exc:
            log.exception("[harper] Background ensure failed")
            message = harper_start_failure_message(exc, download=download)
            # The state is RESOLVING here (ensure_async sets it before submitting this job);
            # record FAILED and failed_at so the cooldown in ensure_async applies.
            # shown stays False until a window actually paints the line: warmup can fail
            # before any document frame exists.
            with self.lock:
                self.state = HarperRuntimeState.FAILED
                self.failed_at = time.monotonic()
                self.start_failure_message = message
                self.start_failure_shown = False
                self.start_failures += 1
            get_grammar_status().start_failed(message)

    def ensure_async(self, user_config_dir: str, bcp47: str) -> bool:
        if not self._acquire_state_lock():
            log.debug("[harper] State lock busy; skipped ensure_async on main thread")
            return False
        try:
            if self.state is HarperRuntimeState.RESOLVING:
                return False
            if self.state is HarperRuntimeState.READY and any(c.is_alive() for c in self.clients.values()):
                return False
            if self.state is HarperRuntimeState.FAILED:
                # Each failed try covers the page number and word count, so someone who
                # stays offline is interrupted less and less often. The cap of 10
                # (5 minutes) limits the wait after the network returns.
                pause = _HARPER_FAIL_COOLDOWN_SEC * min(self.start_failures, 10)
                if time.monotonic() - self.failed_at < pause:
                    return False
            self.state = HarperRuntimeState.RESOLVING
            self.start_failure_shown = False
            try:
                worker_pool.run_in_background(
                    self.ensure_body,
                    user_config_dir,
                    bcp47,
                    name="harper-ensure-ready",
                    dedicated=True,
                )
            except Exception as exc:
                log.exception("[harper] Could not submit ensure job: %s", exc)
                # The rollback is this same hold. A second timed acquire that fails would
                # leave RESOLVING with no job, and a lint holder does not clear that bit.
                self.state = HarperRuntimeState.IDLE
                return False
            return True
        finally:
            self.lock.release()

    def _lint_with_client(
        self,
        client: HarperLSClient,
        text: str,
        bcp47: str,
        *,
        deadline: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Caller holds ``self.lock``."""
        started = time.monotonic()
        lint_text = normalize_spaces_1to1(text)
        error_count = 0
        try:
            results = client.lint(
                lint_text,
                bcp47=bcp47,
                deadline=deadline,
                cancel_event=cancel_event,
            )
            # Harper diagnostics map against `lint_text`, the text actually
            # sent to Harper. Mapping against the original `text` misaligns
            # offsets and line numbers.
            out = _diagnostics_to_errors(text, results, lint_text)
            error_count = len(out["errors"])
            return out
        finally:
            # Wall time of lint + normalize into errors (worker or caller thread).
            elapsed_ms = int((time.monotonic() - started) * 1000)
            if elapsed_ms > 500:
                log.warning(
                    "[harper] slow result elapsed_ms=%s text_len=%s errors=%s",
                    elapsed_ms,
                    len(text),
                    error_count,
                )

    def lint_now(
        self,
        text: str,
        bcp47: str,
        *,
        deadline: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Lint text under self.lock; does not construct clients."""
        if deadline is not None:
            remaining = _deadline_remaining(deadline)
            if remaining <= 0:
                raise HarperLockTimeoutError("Harper LSP lock acquire timeout")
            acquired = self.lock.acquire(timeout=remaining)
        else:
            acquired = self.lock.acquire(timeout=_LINT_BUDGET_SEC)
        if not acquired:
            raise HarperLockTimeoutError("Harper LSP lock acquire timeout")
        try:
            client = next((c for c in self.clients.values() if c.is_alive()), None)
            if client is None:
                if self.state is HarperRuntimeState.READY:
                    log.error("[harper] lint missed: state READY but harper-ls process is dead")
                    self.state = HarperRuntimeState.IDLE
                    return None, "dead_client"
                return None, f"state_{self.state.value}"
            self.state = HarperRuntimeState.READY
            self.linting_client = client
            try:
                res = self._lint_with_client(
                    client,
                    text,
                    bcp47=bcp47,
                    deadline=deadline,
                    cancel_event=cancel_event,
                )
                return res, None
            finally:
                self.linting_client = None
        finally:
            self.lock.release()

    def abort_lint(self) -> None:
        """Close the in-flight lint client without taking ``self.lock``.

        ``harper_try_lint`` calls this when the lint worker is still not
        done after cancel and ``handle.join``. A worker blocked in
        ``HarperLSClient._write`` holds ``self.lock``. ``cancel_event`` is
        polled in ``_read``, not during that write, so cancel plus join
        leaves the lock held and later Harper calls deadlock. Closing the
        client aborts the blocked pipe I/O. ``lint_now`` clears
        ``linting_client`` in its own ``finally`` after the write unblocks.
        This method must not acquire ``self.lock`` (it would wait on that
        same worker) and must not assign ``linting_client`` (a newer lint
        may already have stored another client).
        """
        client = self.linting_client
        if client is not None:
            client.close()

    def note_missed_lint(self) -> None:
        """Record a walk that got None and restart the wait before PROOFREAD_AGAIN."""
        with self._miss_lock:
            self.last_none_at = time.monotonic()
            self._arm_proofread_timer_locked(_HARPER_PROOFREAD_AGAIN_DELAY_SEC)

    def schedule_proofread_after_ready(self) -> None:
        """Ask Writer to walk again once Harper is ready.

        A warmup with no missed text posts at once so the first listener can
        recover. A miss waits until the last None is ``_HARPER_PROOFREAD_AGAIN_DELAY_SEC``
        old, because Writer is often still finishing that walk.
        """
        with self._miss_lock:
            missed = self.last_none_at is not None
        if missed:
            self._broadcast_missed_proofread_if_ready()
            return
        _schedule_proofread_again()

    def stop_proofread_timer(self) -> None:
        """Stop the missed-lint wait. DeadlineThread.stop drops the callback."""
        with self._miss_lock:
            timer = self._proofread_timer
            self._proofread_timer = None
            self.last_none_at = None
        if timer is None:
            return
        timer.stop()

    def _arm_proofread_timer_locked(self, delay: float) -> None:
        timer = self._proofread_timer
        if timer is None:
            timer = DeadlineThread(self._broadcast_missed_proofread_if_ready, name="harper-proofread-again")
            self._proofread_timer = timer
        timer.arm(delay)

    def _broadcast_missed_proofread_if_ready(self) -> None:
        if not self.is_ready():
            return
        with self._miss_lock:
            last_none_at = self.last_none_at
            if last_none_at is None:
                return
            remaining = _HARPER_PROOFREAD_AGAIN_DELAY_SEC - (time.monotonic() - last_none_at)
            if remaining > 0:
                self._arm_proofread_timer_locked(remaining)
                return
            self.last_none_at = None
        _schedule_proofread_again()


runtime = HarperRuntime()


class HarperLSClient:
    binary_path: str
    user_config_dir: str
    _bcp47: str
    heartbeat_fn: Callable[[dict[str, str]], None] | None
    _lsp_settings: dict[str, Any]
    request_id: int
    uri: str
    _doc_version: int
    _doc_opened: bool
    _lint_cancel: threading.Event | None

    def __init__(self, binary_path: str, user_config_dir: str = "", *, bcp47: str, heartbeat_fn: Callable[[dict[str, str]], None] | None = None) -> None:
        self.binary_path = binary_path
        self.user_config_dir = user_config_dir
        self._bcp47 = bcp47
        self.heartbeat_fn = heartbeat_fn
        self._lsp_settings = _harper_lsp_settings(bcp47, user_config_dir)
        self.proc: subprocess.Popen[bytes] | None = None
        self.request_id = 0
        self.uri = f"file:///tmp/writeragent_harper_lint_{time.time_ns()}.txt"
        self._doc_version = 0
        self._doc_opened = False
        self.stdout_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self.stdout_thread: threading.Thread | None = None
        self._lint_cancel = None
        self._initialize()

    def _join_stdout_thread(self, thread: threading.Thread | None) -> None:
        """Wait out the previous reader before publishing a new queue.

        ``_read_loop`` does not put a sentinel on ``stdout_queue`` in ``finally``
        because ``_initialize`` may replace the queue while the prior daemon exits;
        a stray None would make the next lint treat EOF as an empty diagnostic list.
        """
        if thread is None or not thread.is_alive():
            return
        if thread is threading.current_thread():
            return
        thread.join(timeout=_STDOUT_READER_JOIN_SEC)

    def _initialize(self) -> None:
        try:
            old_thread = self.stdout_thread
            if self.proc is not None:
                self.close()
            # Fence the old reader before the swap. It also writes only to the
            # queue captured when it started, so a late finally cannot poison
            # the replacement if this join times out.
            self._join_stdout_thread(old_thread)
            self._doc_version = 0
            self._doc_opened = False
            out_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
            self.stdout_queue = out_queue
            emit_progress(self.heartbeat_fn, _("Starting harper-ls…"))
            # Explanations for non-default flags:
            # - inherit_env: Popen env=None and the sandbox wrapper sees env=None, so Flatpak does not
            #   pass --clear-env (host session, as wrap_command_for_sandbox documents for harper).
            # - new_session=False: child is not a session leader; close signals that process with terminate / kill.
            # - stderr=DEVNULL: no drain thread.
            # - register=False: shutdown_all must not kill_tree this child.
            # - log_start_failure=False: the handler below must see the original exception.
            managed = ManagedSubprocess(
                [self.binary_path, "--stdio"],
                command_wrapper=wrap_command_for_sandbox,
                inherit_env=True,
                new_session=False,
                stderr=subprocess.DEVNULL,
                register=False,
                log_start_failure=False,
                label="harper-ls",
            )
            managed.start()
            assert managed.popen is not None
            self.proc = managed.popen
            self.stdout_thread = threading.Thread(target=self._read_loop, args=(out_queue, managed.popen.stdout), daemon=True)  # nosemgrep: raw-uno-thread-ban
            self.stdout_thread.start()

            deadline = time.monotonic() + _INIT_BUDGET_SEC
            emit_progress(self.heartbeat_fn, _("Initializing Harper LSP…"))
            self._send_request(
                "initialize",
                {
                    "processId": os.getpid(),
                    "rootUri": "file:///tmp",
                    "capabilities": {
                        "textDocument": {
                            "publishDiagnostics": {"relatedInformation": False},
                            "codeAction": {
                                "dynamicRegistration": False,
                                "codeActionLiteralSupport": {"codeActionKind": {"valueSet": ["quickfix"]}},
                            },
                        },
                    },
                },
                deadline=deadline,
            )
            self._write(_lsp_notification("initialized", {}))
        except Exception as e:
            self.close()
            log.exception("[harper] Failed to start/initialize harper-ls")
            raise RuntimeError(f"Failed to start/initialize harper-ls: {e}") from e

    def _read_loop(self, out_queue: queue.Queue[dict[str, Any] | None], stdout: BinaryIO) -> None:
        """Read LSP frames from the stream this thread was started with.

        Binding the queue and stream here keeps a superseded reader from
        pushing EOF onto the new client or consuming frames from the replacement.
        """
        try:
            while True:
                msg = json_rpc_framing.read_frame(stdout)
                if msg is None:
                    break
                out_queue.put(msg)
        except Exception:
            log.exception("[harper] LSP reader failed")
        finally:
            out_queue.put(None)

    def is_alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def _write(self, payload: dict[str, Any]) -> None:
        if not self.proc or self.proc.stdin is None:
            raise RuntimeError("harper-ls process not running")
        json_rpc_framing.write_frame(cast("BinaryIO", self.proc.stdin), payload)

    def _read(self, deadline: float) -> dict[str, Any] | None:
        if not self.proc:
            raise RuntimeError("harper-ls process not running")
        # Snapshot the event for this lint. With no event, the read is one get with
        # the full deadline, so a plain timeout fails on the first empty read.
        cancel = self._lint_cancel
        while True:
            if cancel is not None and cancel.is_set():
                raise TimeoutError("Harper LSP operation cancelled")
            remaining = _deadline_remaining(deadline)
            if remaining <= 0:
                raise TimeoutError("Harper LSP operation timed out")
            timeout = remaining if cancel is None else min(remaining, _HARPER_CANCEL_POLL_SEC)
            try:
                return self.stdout_queue.get(timeout=timeout)
            except queue.Empty:
                if cancel is None or _deadline_remaining(deadline) <= 0:
                    raise TimeoutError("Harper LSP operation timed out")

    def _read_and_handle(self, deadline: float) -> dict[str, Any] | None:
        while True:
            msg = self._read(deadline)
            if not msg:
                return None
            if "id" not in msg or "method" not in msg:
                return msg
            if msg["method"] == "workspace/configuration":
                self._write(_lsp_response(msg["id"], [self._lsp_settings]))
            else:
                self._write(_lsp_response(msg["id"], None))

    def _send_request(self, method: str, params: dict[str, Any], *, deadline: float) -> dict[str, Any]:
        self.request_id += 1
        req_id = self.request_id
        self._write(_lsp_request(req_id, method, params))

        while _deadline_remaining(deadline) > 0:
            msg = self._read_and_handle(deadline)
            if msg is None:
                raise RuntimeError(f"harper-ls closed before {method} response")
            if msg.get("id") == req_id:
                return msg
        raise TimeoutError("Harper LSP operation timed out")

    def _sync_document(self, text: str, version: int) -> None:
        if not self._doc_opened:
            self._write(_lsp_notification("textDocument/didOpen", {"textDocument": {"uri": self.uri, "languageId": "markdown", "version": version, "text": text}}))
            self._doc_opened = True
        else:
            self._write(_lsp_notification("textDocument/didChange", {"textDocument": {"uri": self.uri, "version": version}, "contentChanges": [{"text": text}]}))

    def _apply_bcp47(self, bcp47: str) -> None:
        if bcp47 == self._bcp47:
            return
        self._bcp47 = bcp47
        self._lsp_settings = _harper_lsp_settings(bcp47, self.user_config_dir)
        # harper-ls answers a configuration change by publishing diagnostics for every open
        # document, without a version and before it has relinted the new text. Close the
        # document and lint the next text under a new URI, so that publish cannot be taken
        # for the result of the next lint.
        if self._doc_opened:
            self._write(_lsp_notification("textDocument/didClose", {"textDocument": {"uri": self.uri}}))
            self._doc_opened = False
            self.uri = f"file:///tmp/writeragent_harper_lint_{time.time_ns()}.txt"
        self._write(_lsp_notification("workspace/didChangeConfiguration", {"settings": self._lsp_settings}))

    def _collect_diagnostics(self, version: int, deadline: float) -> list[Any]:
        """Wait for ``publishDiagnostics`` for this document version.

        ``_read_loop`` enqueues ``None`` on stdout EOF and on a reader
        crash. Treating that falsy result as the end of diagnostics and
        returning ``[]`` makes ``lint`` look successful, and the fast
        path caches the sentence with no errors so Writer does not walk
        it again. A real publish with ``diagnostics: []`` is still a
        clean sentence. The sentinel, a dead process, and a timeout are
        not.
        """
        while _deadline_remaining(deadline) > 0:
            if not self.is_alive() and self.stdout_queue.empty():
                raise RuntimeError("harper-ls process died before publishDiagnostics")
            msg = self._read_and_handle(deadline)
            if msg is None:
                raise RuntimeError("harper-ls closed before publishDiagnostics")

            if msg.get("method") == "textDocument/publishDiagnostics":
                params = msg.get("params", {})
                if params.get("uri") == self.uri:
                    msg_version = params.get("version")
                    if msg_version is not None and msg_version < version:
                        continue
                    diagnostics = params.get("diagnostics", [])
                    if not isinstance(diagnostics, list):
                        raise RuntimeError("harper-ls publishDiagnostics payload was not a list")
                    return diagnostics
        raise TimeoutError("Harper LSP operation timed out")

    def _suggestions_for_diagnostic(self, diag: dict[str, Any], deadline: float) -> list[str]:
        suggestions: list[str] = []
        res = self._send_request("textDocument/codeAction", {"textDocument": {"uri": self.uri}, "range": diag["range"], "context": {"diagnostics": [diag]}}, deadline=deadline)
        if isinstance(res.get("result"), list):
            for action in res["result"]:
                if action.get("kind") == "quickfix":
                    edit = action.get("edit", {})
                    changes = edit.get("changes", {})
                    for change_list in changes.values():
                        for chg in change_list:
                            new_text = chg.get("newText")
                            if new_text is not None and new_text not in suggestions:
                                suggestions.append(new_text)
        return suggestions

    def lint(
        self,
        text: str,
        bcp47: str,
        *,
        deadline: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> list[Any]:
        # One lint at a time: HarperRuntime.lint_now holds runtime.lock across this call.
        if deadline is None:
            deadline = time.monotonic() + _LINT_BUDGET_SEC
        previous_cancel = self._lint_cancel
        self._lint_cancel = cancel_event
        try:
            if cancel_event is not None and cancel_event.is_set():
                raise TimeoutError("Harper LSP operation cancelled")
            if not self.is_alive():
                self._initialize()

            self._apply_bcp47(bcp47)
            self._doc_version += 1
            version = self._doc_version

            try:
                self._sync_document(text, version)
                diagnostics = self._collect_diagnostics(version, deadline)
                results: list[Any] = [{"diagnostic": diag, "suggestions": []} for diag in diagnostics]
                try:
                    for item in results:
                        item["suggestions"] = self._suggestions_for_diagnostic(item["diagnostic"], deadline)
                except Exception as exc:
                    raise HarperSuggestionsError(results) from exc
                return results
            except Exception:
                log.exception("[harper] Exception during linting, closing client")
                self.close()
                raise
        finally:
            self._lint_cancel = previous_cancel

    def close(self) -> None:
        """Tear down harper-ls without blocking on stuck pipes or the reader.

        Writing LSP shutdown/exit and waiting is not safe: on Windows a
        hung harper-ls fills the stdin pipe, ``stdin.write`` blocks forever,
        and the process (or an xdist worker) never exits.
        Closing **stdout** while ``_read_loop`` is blocked in ``readline`` also
        deadlocks on Windows. Close stdin only, terminate/kill
        so process death unblocks the reader, join the stdout thread with a short
        timeout, then close stdout. ManagedSubprocess.close() and kill_tree() are
        a different shutdown and are not used here.
        """
        proc = self.proc
        self.proc = None
        thread = self.stdout_thread
        self.stdout_thread = None
        self._doc_opened = False
        if proc is None:
            self._join_stdout_thread(thread)
            return
        if proc.stdin is not None:
            best_effort(proc.stdin.close, "harper stdin close failed")
        if proc.poll() is None:
            def _kill() -> None:
                proc.kill()
                proc.wait(timeout=0.5)

            try:
                proc.terminate()
                proc.wait(timeout=0.5)
            except Exception:
                best_effort(_kill, "[harper] kill after terminate failed")
        # Process death unblocks readline; join before closing stdout.
        self._join_stdout_thread(thread)
        if proc.stdout is not None:
            best_effort(proc.stdout.close, "harper stdout close failed")


def lsp_range_to_offset(text: str, line: int, character: int) -> int:
    """Convert LSP 0-indexed line/character (UTF-16 code units) to a Python string offset."""
    # Line endings are (\r\n|\r|\n) only. str.splitlines() also
    # splits on Unicode separators (\u2028, \x0b, \x0c, \x1c-\x1e,
    # \x85), so character offsets diverge from the LSP server. LSP
    # ends lines only on \r\n, \r, and \n.
    if "\n" not in text and "\r" not in text:
        lines = [text] if text else []
    else:
        parts = re.split(r"(\r\n|\r|\n)", text)
        lines = [parts[i] + parts[i + 1] for i in range(0, len(parts) - 1, 2)]
        if parts[-1]:
            lines.append(parts[-1])
    if line >= len(lines):
        return len(text)
    pos = _LSP_POSITION_CODEC.position_from_client_units(lines, ClientPosition(line=line, character=character))
    offset = sum(len(lines[i]) for i in range(pos.line))
    return min(offset + pos.character, len(text))


def shutdown_harper_runtime() -> None:
    """Quit hook and pytest teardown: close every cached harper-ls client."""
    runtime.shutdown()


register_quit_hook(shutdown_harper_runtime)


def _broadcast_proofread_again() -> None:
    """Writer may have already walked the document while harper-ls was starting."""
    grammar_registry.broadcast_proofread_again(log_prefix="[harper]")


def _schedule_proofread_again() -> None:
    try:
        main.post(_broadcast_proofread_again)
    except Exception as e:
        log.debug("[harper] Could not schedule PROOFREAD_AGAIN: %s", e)


def harper_ensure_ready_async(user_config_dir: str, bcp47: str) -> bool:
    """Start at most one download/start job. Returns True if a job was submitted."""
    return runtime.ensure_async(user_config_dir, bcp47)


def maybe_start_harper_async(user_config_dir: str) -> bool:
    """Start background warmup of harper-ls if Harper is the active/enabled grammar engine.

    Call after ``init_config`` so ``user_config_dir`` is the LibreOffice profile folder
    (parent of writeragent.json). Empty path is a no-op. Returns True if submitted.
    """
    if grammar_settings.provider() != "harper" or not user_config_dir:
        return False
    return harper_ensure_ready_async(user_config_dir, _DEFAULT_BCP47)


def harper_try_lint(text: str, user_config_dir: str, bcp47: str, *, ctx: Any, spelling: bool = True) -> dict[str, Any] | None:
    """Lint now if harper-ls is already in-process; else kick one ensure and return None.

    Never downloads or ``Popen``s on the caller thread (UNO ``doProofreading``).
    A ``None`` return is never silent: failures log ERROR, not-ready walks emit obs.
    With ``spelling=False`` the spelling findings are left out where LibreOffice has a spell
    checker for the locale, so a misspelling is not marked twice.

    The blocking LSP wait runs on a dedicated worker and the caller uses
    ``wait_while_pumping`` so typing stays alive. Writer runs ``doProofreading`` on a
    linguistic worker (``Dummy-*``), not VCL, so the helper only waits there and the
    main thread keeps running its own event loop.
    """
    if not user_config_dir:
        log.error("[harper] lint skipped: empty user config dir")
        return None

    try:
        box: dict[str, Any] = {}
        done = threading.Event()
        cancel_event = threading.Event()

        # VCL proofreading has no Stop, so the dialog budget is 2 s; Dummy-* stays 15 s.
        budget = _DIALOG_LINT_BUDGET_SEC if main.is_current() else _LINT_BUDGET_SEC
        # One clock for the waiter and the worker. A late worker must not start
        # a fresh budget after the caller has already timed out.
        deadline = time.monotonic() + budget

        def _worker() -> None:
            try:
                box["result"], box["none_reason"] = runtime.lint_now(
                    text,
                    bcp47=bcp47,
                    deadline=deadline,
                    cancel_event=cancel_event,
                )
            except Exception as exc:
                box["exc"] = exc
            finally:
                done.set()

        handle = worker_pool.run_in_background(_worker, name="harper-lint-wait", dedicated=True)
        vcl_pumping.wait_while_pumping(done, ctx, timeout=_deadline_remaining(deadline))
        if not done.is_set():
            # Cancel unblocks the worker's queue poll so join finishes within
            # _HARPER_CANCEL_JOIN_SEC instead of holding runtime.lock for the rest of _LINT_BUDGET_SEC.
            cancel_event.set()
            handle.join(timeout=_HARPER_CANCEL_JOIN_SEC)
            if not done.is_set():
                runtime.abort_lint()
        if "exc" in box:
            raise box["exc"]
        if not done.is_set():
            raise TimeoutError("Harper LSP operation timed out")
        res = box.get("result")
        none_reason = box.get("none_reason")
    except HarperLockTimeoutError:
        grammar_obs("harper_try_lint_none", reason="lock_timeout", ensure_submitted=False)
        runtime.note_missed_lint()
        return None
    except Exception as exc:
        # Do not restart harper-ls (Popen) on the linguistic thread: the
        # background ensure below restarts it. Leave the state IDLE; FAILED
        # would start the retry pause and that ensure call would no-op.
        # After _MAX_LINT_FAILURES consecutive failures on the same text, return
        # a give-up marker so the caller caches it in memory only (not saved
        # with the document) and moves on to sentences behind it.
        # A give-up returns any published errors. Dropping the diagnostics
        # would leave no underline for this sentence.
        log.exception("[harper] lint failed on ready client; empty aErrors this walk")
        runtime.failed_lints[text] += 1
        gave_up = runtime.failed_lints[text] >= _MAX_LINT_FAILURES
        if not gave_up:
            runtime.note_missed_lint()
        runtime.mark_idle()
        harper_ensure_ready_async(user_config_dir, bcp47)
        if gave_up:
            log.error("[harper] giving up on sentence after %d lint failures (text_len=%d)", runtime.failed_lints[text], len(text))
            kept = exc.results if isinstance(exc, HarperSuggestionsError) else []
            return {**_diagnostics_to_errors(text, kept, normalize_spaces_1to1(text)), "gave_up": True}
        return None

    if res is None:
        runtime.note_missed_lint()
        submitted = harper_ensure_ready_async(user_config_dir, bcp47)
        if none_reason != "dead_client":
            grammar_obs("harper_try_lint_none", reason=none_reason or "unknown", ensure_submitted=submitted)
        return None
    runtime.failed_lints.pop(text, None)
    if not spelling and bcp47 in refresh_lo_spellchecker_tags(ctx):
        return {**res, "errors": [e for e in res["errors"] if e["type"] != SPELL_RULE]}
    return res


def harper_lint_words(text: str, user_config_dir: str, bcp47: str) -> dict[str, Any] | None:
    """Lint *text* on the calling worker thread, for the spell checker's word queue.

    None means harper-ls is not running yet (one start is submitted). A lint that fails counts
    as "no findings", so the queue does not send the same words again and again. No UNO calls
    here: the main thread may be waiting for this answer with the SolarMutex held.
    """
    if not user_config_dir:
        return {"errors": []}
    try:
        res, _reason = runtime.lint_now(text, bcp47=bcp47, deadline=time.monotonic() + _LINT_BUDGET_SEC)
    except HarperLockTimeoutError:
        return None
    except Exception:
        log.exception("[harper] word lint failed; the words count as correct")
        runtime.mark_idle()
        harper_ensure_ready_async(user_config_dir, bcp47)
        return {"errors": []}
    if res is None:
        harper_ensure_ready_async(user_config_dir, bcp47)
    return res


def normalize_spaces_1to1(text: str) -> str:
    """Normalize non-standard Unicode spaces (NBSP, CJK spaces, etc.) to ASCII ' '.

    Preserves exact 1:1 character length and offsets for LSP coordinate mapping.
    Leaves newlines ('\\n', '\\r') untouched.
    """
    return "".join(" " if ch.isspace() and ch not in "\r\n" else ch for ch in text)


def _diagnostics_to_errors(text: str, results: list[Any], lint_text: str) -> dict[str, Any]:
    """Map LSP ranges against *lint_text* (what Harper saw); slice "wrong" from *text*.

    normalize_spaces_1to1 keeps offsets 1:1, so the original text shows the user's characters.
    """
    errors = []
    for item in results:
        diag = item["diagnostic"]
        suggestions = item["suggestions"]

        msg = diag.get("message", "")
        code = diag.get("code", "Grammar")

        diag_range = diag.get("range", {})
        start_pos = diag_range.get("start", {})
        end_pos = diag_range.get("end", {})

        start_offset = lsp_range_to_offset(lint_text, start_pos.get("line", 0), start_pos.get("character", 0))
        end_offset = lsp_range_to_offset(lint_text, end_pos.get("line", 0), end_pos.get("character", 0))
        length = max(0, end_offset - start_offset)

        errors.append(
            {
                "wrong": text[start_offset:end_offset],
                "correct": suggestions[0] if suggestions else "",
                "n_error_start": start_offset,
                "n_error_length": length,
                "short_comment": msg,
                "full_comment": msg,
                "rule_identifier": make_rule_identifier(HARPER_RULE_PREFIX, code),
                "suggestions": suggestions[:5],
                "reason": msg,
                "type": code,
            }
        )

    return {"errors": errors}
