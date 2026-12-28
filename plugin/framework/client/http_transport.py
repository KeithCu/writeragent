# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""One HTTP transport for stream, sync chat, image, speech, and catalog.

Stop, connect-vs-read timeout, retry, and strict JSON live here. Secret
redaction, URL checks, and redirect policy live in ``http_security``.
Callers do not keep a second copy.

Concurrency: each ``LlmHttpTransport`` owns one keep-alive HTTP connection
(the stdlib ``http.client`` object). That object is not safe for two threads
to ``request`` / ``getresponse`` at once, so callers create a **new**
``LlmClient`` (and thus a new transport) per job — sidebar chat, grammar, a
Calc ``=PROMPT()`` cell, and smolagents each have their own. Catalog, speech,
image-URL downloads, and web search use a short-lived transport around
``exchange``.
When the user hits Stop, another thread calls ``close()`` and shuts the
socket while the worker may still be blocked in ``getresponse``. That abort
is intentional. Do not put a lock around ``send()`` to make HTTP thread-safe:
Stop would then wait for the full network timeout. DNS is the exception:
``connect()`` blocks before ``sock`` exists, so Stop runs connect on a
dedicated worker and abandons it. Details: docs/framework/threading.md.
"""

from __future__ import annotations

from dataclasses import dataclass
import http.client
import json
import logging
import socket
import threading
import time
from typing import Any, Callable, Literal

from plugin.framework.send_cancellation import SendCancellation, is_cancelled
from plugin.framework.worker_pool import run_in_background

from plugin.framework.constants import LLM_CONNECT_TIMEOUT_SEC, USER_AGENT
from plugin.framework.errors import NetworkError, format_error_message

from . import http_security
from .errors import RETRYABLE_HTTP_STATUS, format_http_error_response
from .provider_detection import is_openrouter_endpoint
from .request_controls import (
    RETRY_MAX_DELAY_SEC,
    RequestPacer,
    RetryBudget,
    StreamOverload,
    backoff_delay_sec,
    emit_retry_status,
    enable_local_unverified,
    get_unverified_ssl_context,
    get_verified_ssl_context,
    mark_host_sent,
    over_cap_retry_message,
    pacing_key,
    parse_retry_after,
    parse_retry_after_ms,
    remember_host_gap,
    request_model_from_body,
    retry_after_exceeds_cap,
    rollback_host_gap,
    ssl_mode_for,
    stopped_error,
    wait_abortable,
    wait_host_gap,
)

log = logging.getLogger(__name__)

_MAX_REDIRECTS = 5
# Error text only needs the start of the body, and the connection is closed after it.
_ERROR_BODY_MAX_BYTES = 1024 * 1024

HttpObserve = Callable[[Any, str, str, Any], str]
HttpSender = Callable[..., http.client.HTTPResponse]


def parse_strict_json(raw: Any) -> Any:
    """Parse provider bytes with ``json.loads`` only.

    ``safe_json_loads`` repairs truncated model text, which would turn a cut-off
    envelope or catalog into a finished-looking dict. Provider envelopes and
    catalogs are not model text. A decode failure is ``BAD_RESPONSE``, not a
    reply.
    """
    try:
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8")
        return json.loads(raw)
    except (ValueError, TypeError, RecursionError) as exc:
        raise NetworkError("LLM response was not JSON", code="BAD_RESPONSE") from exc


@dataclass(eq=False)
class HttpResult:
    """Buffered HTTP result. ``parsed`` is set only for strict JSON."""

    status: int
    body: bytes
    content_type: str
    parsed: Any = None


class LlmHttpTransport:
    """Own persistent chat HTTP connections plus pacing, jittered retries, per-host cooldown, and local TLS fallback."""

    _endpoint_getter: Callable[[], str]
    _timeout_getter: Callable[[], int | float]
    _pacer: RequestPacer
    _openrouter_getter: Callable[[], bool] | None
    _connect_timeout: float
    request_started: bool

    def __init__(
        self,
        endpoint_getter: Callable[[], str],
        timeout_getter: Callable[[], int | float],
        *,
        openrouter_getter: Callable[[], bool] | None = None,
        connect_timeout: float | None = None,
    ) -> None:
        self._endpoint_getter = endpoint_getter
        self._timeout_getter = timeout_getter
        self._pacer = RequestPacer()
        self._openrouter_getter = openrouter_getter
        # None means the shared LLM connect budget; callers whose host should answer fast (web search) pass a shorter one.
        self._connect_timeout = LLM_CONNECT_TIMEOUT_SEC if connect_timeout is None else float(connect_timeout)
        self.request_started = False
        self._persistent_conn: http.client.HTTPConnection | http.client.HTTPSConnection | None = None
        self._conn_key: tuple[str, str, int, str] | None = None
        # Saved independently of conn.sock because http.client clears conn.sock
        # inside getresponse() for Connection: close and HTTP/1.0 replies.
        self._sock: Any = None
        # Set while exchange follows a redirect onto a different origin.
        # Cleared before exchange returns so the next chat send uses the
        # configured endpoint again.
        self._redirect_origin: str | None = None

    def _current_endpoint(self) -> str:
        return self._redirect_origin or self._endpoint_getter()

    def _endpoint_parts(self) -> tuple[str, str, int]:
        return http_security.origin_key(self._current_endpoint())

    def pacing_key_for_model(self, model: str | None = None) -> str:
        _unused, host, port = self._endpoint_parts()
        endpoint = self._current_endpoint()
        explicit = bool(self._openrouter_getter and self._openrouter_getter())
        return pacing_key(host, model, port=port, openrouter=is_openrouter_endpoint(endpoint, explicit_is_openrouter=explicit))

    def _absolute_url(self, path: str) -> str:
        scheme, host, port = self._endpoint_parts()
        default = 443 if scheme == "https" else 80
        shown = http_security.bracket_ipv6_host(host)
        origin = f"{scheme}://{shown}" if port == default else f"{scheme}://{shown}:{port}"
        if not path.startswith("/"):
            path = "/" + path
        return origin + path

    def get_connection(self) -> http.client.HTTPConnection | http.client.HTTPSConnection:
        """Get or create a persistent ``http.client`` connection."""
        scheme, host, port = self._endpoint_parts()
        ssl_mode = ssl_mode_for(scheme, host)
        new_key = (scheme, host, port, ssl_mode)

        if self._persistent_conn:
            if self._conn_key != new_key:
                log.debug("Closing old connection to %s, opening new to %s", self._conn_key, new_key)
                self.close()
            else:
                return self._persistent_conn

        log.debug("Opening new connection to %s://%s:%s", scheme, host, port)
        self._conn_key = new_key
        # The constructor timeout is the connect budget, not request_timeout
        # (default 120). A dead host must not block DNS/TCP for the full stream
        # stall. send() raises the socket to the Settings read timeout after
        # connect returns.
        if scheme == "https":
            ssl_context = get_verified_ssl_context() if ssl_mode == "verified" else get_unverified_ssl_context()
            self._persistent_conn = http.client.HTTPSConnection(host, port, context=ssl_context, timeout=self._connect_timeout)
        else:
            self._persistent_conn = http.client.HTTPConnection(host, port, timeout=self._connect_timeout)

        # http.client defaults auto_open=1, so Stop's conn.close() between the
        # last stop check and conn.request() would silently reconnect and send.
        # auto_open = 0 makes a closed connection raise NotConnected instead.
        self._persistent_conn.auto_open = 0

        return self._persistent_conn

    def _shutdown_socket(self, sock: Any) -> None:
        if not sock:
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            log.debug("persistent socket shutdown failed", exc_info=True)

    def _active_socket(
        self,
        conn: http.client.HTTPConnection | http.client.HTTPSConnection | None,
        sock: Any,
    ) -> Any:
        # http.client calls self.close() inside getresponse() for
        # Connection: close and HTTP/1.0 replies (http/client.py
        # HTTPConnection.getresponse), setting conn.sock to None while the
        # response still holds the socket via response.fp. Fall back to our
        # saved reference so Stop and the tail timeout still reach it.
        return (conn.sock if conn is not None else None) or sock

    def set_socket_timeout(self, timeout_sec: float | None) -> None:
        """Apply a timeout to the active socket, including after ``Connection: close`` detached ``conn.sock``."""
        sock = self._active_socket(self._persistent_conn, self._sock)
        if sock is None:
            return
        try:
            sock.settimeout(timeout_sec)
        except OSError:
            log.debug("persistent socket settimeout failed", exc_info=True)

    def close(self) -> None:
        conn = self._persistent_conn
        sock = self._sock
        if not conn and not sock:
            return
        conn_key = self._conn_key
        self._persistent_conn = None
        self._conn_key = None
        self._sock = None
        try:
            log.debug("Closing persistent connection to %s", conn_key)
            self._shutdown_socket(self._active_socket(conn, sock))
            if conn is not None:
                conn.close()
        except Exception:
            log.debug("persistent connection close failed", exc_info=True)

    def _drop_stopped_connection(
        self,
        conn: http.client.HTTPConnection | http.client.HTTPSConnection | None,
    ) -> None:
        """Close the connection a stopped or timed-out call was using, and no other.

        ``None`` means the transport had already closed it when the call began.
        The worker can finish after a later request opened a new connection, so
        there is nothing left here to close.
        """
        if conn is None:
            return
        if conn is self._persistent_conn:
            self.close()
            return
        try:
            self._shutdown_socket(conn.sock)
            conn.close()
        except Exception:
            log.debug("stopped connection close failed", exc_info=True)

    def _raise_if_stopped(
        self,
        cancel: SendCancellation | None,
        conn: http.client.HTTPConnection | http.client.HTTPSConnection | None = None,
    ) -> None:
        if is_cancelled(cancel):
            if conn is not None:
                self._drop_stopped_connection(conn)
            else:
                self.close()
            raise stopped_error()

    def send(
        self,
        method: str,
        path: str,
        body: Any,
        headers: dict[str, str],
        *,
        cancel: SendCancellation | None = None,
        status_callback: Callable[[str], None] | None = None,
        _allow_stale_resend: bool = True,
    ) -> http.client.HTTPResponse:
        """Send one request on the persistent connection and return its response."""
        self.request_started = False
        key = self.pacing_key_for_model(request_model_from_body(body))
        if not wait_host_gap(key, cancel, status_callback):
            raise stopped_error()
        conn = self.get_connection()
        # Refresh read timeout from Settings on each request for keep-alive connections.
        read_timeout = self._timeout_getter()
        sock = conn.sock
        # Captured before connect(). A socket http.client already holds is a
        # reused keep-alive connection. A fresh connect leaves this false even
        # after sock is assigned.
        reused_socket = isinstance(sock, socket.socket)
        if sock is None:
            self._sock = None
            # A reused keep-alive socket is already set; request() must not
            # be asked to connect again or it replaces that socket.
            # Stop already latched: do not start DNS.
            self._raise_if_stopped(cancel, conn)
            self._connect_abortable(conn, cancel)
            sock = conn.sock
        self._sock = sock
        conn.timeout = read_timeout
        if sock is not None:
            sock.settimeout(read_timeout)
        self._raise_if_stopped(cancel, conn)
        self._pacer.wait_before_send()
        self._raise_if_stopped(cancel, conn)
        if not any(k.lower() == "user-agent" for k in headers):
            headers = dict(headers)
            headers["User-Agent"] = USER_AGENT
        try:
            self.request_started = True
            conn.request(method, path, body=body, headers=headers)
            self._pacer.mark_sent()
            mark_host_sent(key)
            if cancel is not None:
                return self._run_abortable(conn, cancel, name="http-getresponse", fn=conn.getresponse)
            return conn.getresponse()
        except (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError):
            # A keep-alive socket the peer already closed raises
            # RemoteDisconnected, BrokenPipeError, or ConnectionResetError
            # inside request() or getresponse(), before any response bytes.
            # That would spend a retry, call remember_host_gap, and show
            # "Provider busy". Only when this socket was already open: a
            # failure while connecting a new socket still uses the budget.
            # Close and send this same request once. Do not reconnect if Stop
            # was requested.
            if is_cancelled(cancel) or not reused_socket or not _allow_stale_resend:
                raise
            log.debug("Keep-alive socket failed before a response; reconnecting once")
            self._drop_stopped_connection(conn)
            return self.send(method, path, body, headers, cancel=cancel, status_callback=status_callback, _allow_stale_resend=False)

    def _run_abortable(
        self,
        conn: http.client.HTTPConnection | http.client.HTTPSConnection | None,
        cancel: SendCancellation | None,
        *,
        name: str,
        fn: Callable[[], Any],
        timeout_sec: float | None = None,
    ) -> Any:
        """Run a blocking socket call on a dedicated worker so Stop aborts promptly.

        On Windows ``shutdown(SHUT_RDWR)`` does not wake a thread blocked in
        ``select()``/``recv()``, and closing the raw fd from another thread
        races with ``http.client``/``SocketIO`` reference counting on POSIX.
        Polling ``cancel`` from the caller thread aborts within 50 ms on every
        platform without touching the socket fd behind ``SocketIO``'s back.
        """
        outcome: dict[str, Any] = {}
        done = threading.Event()
        cancelled = threading.Event()

        def _worker() -> None:
            try:
                outcome["value"] = fn()
            except Exception as exc:
                outcome["error"] = exc
            finally:
                done.set()
                if cancelled.is_set():
                    self._drop_stopped_connection(conn)

        # dedicated: the caller joins this worker. A pooled job joined from
        # a pool thread deadlocks the two-worker background pool.
        handle = run_in_background(_worker, name=name, dedicated=True)
        deadline = (time.monotonic() + float(timeout_sec)) if timeout_sec is not None else None
        while not done.is_set():
            if is_cancelled(cancel):
                cancelled.set()
                self._drop_stopped_connection(conn)
                raise stopped_error()
            wait_sec = 0.05
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    cancelled.set()
                    self._drop_stopped_connection(conn)
                    # TimeoutError is an OSError, so the shared retry budget can
                    # try again. It must not be the Settings read/stall budget.
                    raise TimeoutError("timed out")
                wait_sec = min(wait_sec, remaining)
            done.wait(wait_sec)
        handle.join(timeout=0.05)
        # Stop's socket shutdown can wake the worker (returning EOF or raising
        # AttributeError after conn.close() clears response.fp) before the poll
        # loop observes cancellation; treat that as STOPPED, not a short body.
        if is_cancelled(cancel):
            cancelled.set()
            self._drop_stopped_connection(conn)
            raise stopped_error()
        error = outcome.get("error")
        if isinstance(error, Exception):
            raise error
        return outcome.get("value")

    def _connect_abortable(self, conn: http.client.HTTPConnection | http.client.HTTPSConnection, cancel: SendCancellation | None) -> None:
        """Connect without waiting out the read budget, and without ignoring Stop."""
        conn.timeout = self._connect_timeout
        self._run_abortable(conn, cancel, name="http-connect", fn=conn.connect, timeout_sec=self._connect_timeout)

    def _read_abortable(self, read: Callable[[], bytes], cancel: SendCancellation | None) -> bytes:
        """Run a response-body read via ``_run_abortable`` when a cancel scope is active."""
        if cancel is None:
            return read()
        raw: bytes = self._run_abortable(self._persistent_conn, cancel, name="http-read", fn=read)
        return raw

    def _wait_before_retry(
        self,
        delay: float,
        *,
        model: str | None,
        cancel: SendCancellation | None,
        status_callback: Callable[[str], None] | None,
    ) -> None:
        """Store *delay* as the next-send gap for this model's pacing key, show it, and wait it out.

        Other jobs on the same key wait the same gap before their next send. Stop
        restores the gap this wait replaced, so the user's next request is not
        held back by a retry that never ran, but keeps a gap another job stored
        since, because that provider is still busy, and raises ``stopped_error()``.
        """
        key = self.pacing_key_for_model(model)
        change = remember_host_gap(key, delay)
        emit_retry_status(status_callback, delay)
        if not wait_abortable(delay, cancel):
            if change is not None:
                rollback_host_gap(key, *change)
            raise stopped_error()

    def handle_http_status(
        self,
        response: Any,
        *,
        request_body: Any,
        path: str,
        retries_left: int,
        emitted_any: bool,
        cancel: SendCancellation | None = None,
        status_callback: Callable[[str], None] | None = None,
        attempt: int = 1,
        secrets: list[str] | None = None,
        observe_http_error: HttpObserve | None = None,
        error_source: str | None = None,
    ) -> None:
        """On non-200: retry 429/503/529 while attempts remain; else raise.

        Reads the error body once. ``observe_http_error`` is the chat 500
        diagnostic hook; catalog and speech omit it and still get redaction.
        ``error_source`` labels the host in default error messages for non-LLM callers.
        A normal return means the caller should retry.
        """
        if is_cancelled(cancel):
            self.close()
            raise stopped_error()
        status = response.status
        err_body = self._read_abortable(lambda: response.read(_ERROR_BODY_MAX_BYTES), cancel).decode("utf-8", errors="replace")
        wire_secrets = http_security.collect_secrets(secrets, http_security.secrets_from_target(path))
        if observe_http_error is not None:
            message = observe_http_error(response, err_body, path, request_body)
        else:
            message = format_http_error_response(
                status, response.reason or "", err_body, source=error_source
            )
        message = http_security.redact_secrets(message, wire_secrets)
        safe_target = http_security.public_target(path)
        if observe_http_error is None:
            log.error("HTTP %s for %s: %s", status, safe_target, message)
        self.close()
        if is_cancelled(cancel):
            raise stopped_error()
        model = request_model_from_body(request_body)
        retry_after = parse_retry_after(response.getheader("Retry-After"))
        if retry_after is None:
            retry_after = parse_retry_after_ms(response.getheader("retry-after-ms"))
        details: dict[str, Any] = {"url": safe_target, "status": status}
        if retry_after_exceeds_cap(retry_after):
            assert retry_after is not None
            remember_host_gap(self.pacing_key_for_model(model), RETRY_MAX_DELAY_SEC)
            message = over_cap_retry_message(message, retry_after)
            raise NetworkError(message, code="HTTP_ERROR", details=details)
        if status in RETRYABLE_HTTP_STATUS and retries_left > 0 and not emitted_any:
            delay = backoff_delay_sec(attempt=attempt, retry_after_sec=retry_after)
            log.warning("Retrying HTTP %s after %.3fs (Retry-After=%s attempt=%s left=%s)", status, delay, retry_after, attempt, retries_left)
            self._wait_before_retry(delay, model=model, cancel=cancel, status_callback=status_callback)
            return
        raise NetworkError(message, code="HTTP_ERROR", details=details)

    def exchange(
        self,
        method: str,
        path: str,
        body: Any,
        headers: dict[str, str] | None = None,
        *,
        cancel: SendCancellation | None = None,
        status_callback: Callable[[str], None] | None = None,
        parse_json: bool = False,
        sender: HttpSender | None = None,
        secrets: list[str] | None = None,
        on_retry: Callable[[], None] | None = None,
        after_read: Callable[[Any], None] | None = None,
        observe_http_error: HttpObserve | None = None,
        retry_log_message: str = "Retrying HTTP request on a fresh connection",
        max_bytes: int | None = None,
        on_bad_request: Callable[[bytes, BaseException], bytes | None] | None = None,
        ok_statuses: frozenset[int] = frozenset({200}),
        error_source: str | None = None,
    ) -> HttpResult:
        """Buffered request with the shared stop, timeout, retry, and redaction.

        ``parse_json`` uses :func:`parse_strict_json`. Truncated JSON raises
        ``BAD_RESPONSE`` instead of becoming a repaired object. Statuses in
        ``ok_statuses`` are returned as a normal ``HttpResult`` (body read,
        ``parse_json`` applied); the default is 200 only. ``error_source``
        labels the host in default HTTP error messages.

        301/302/303/307/308 are followed up to ``_MAX_REDIRECTS`` hops.
        301/302/303 switch a non-GET to GET and drop the body. 307/308 keep
        the method and body. A redirect onto another host drops secret
        headers and opens a new connection. That host is not kept as the
        persistent chat endpoint.

        This method owns redirect handling and response reads;
        :meth:`RetryBudget.run_with_retries` only sequences attempts.
        Streaming uses :meth:`stream` on the same transport with the same split.
        """
        budget = RetryBudget(
            self,
            cancel=cancel,
            status_callback=status_callback,
            on_bad_request=on_bad_request,
        )
        wire_headers = dict(headers or {})
        self._redirect_origin = None
        redirects_followed = 0
        current_model: str | None = None
        wire_secrets: list[str] | None = None

        def on_connection_error(err: Exception) -> None:
            budget.connection_outcome(
                err,
                fatal=budget.body_in_hand,
                attempt_charged=budget.attempt_charged,
                secrets=wire_secrets,
                path=path,
                model=current_model,
                retry_log_message=retry_log_message,
                close_on_fatal=False,
            )

        def read_body(resp: http.client.HTTPResponse) -> bytes:
            # Shared by redirect body drains and the final response body.
            # Bounded reads use the socket's read timeout; Stop aborts via _read_abortable.
            if max_bytes is not None:
                bounded_limit = max_bytes

                def read() -> bytes:
                    return self._read_bounded_response(resp, max_bytes=bounded_limit, cancel=cancel)
            else:
                read = resp.read
            return self._read_abortable(read, cancel)

        def dispatch(current_body: Any) -> tuple[Literal["again", "done"], Any]:
            nonlocal method, path, wire_headers, redirects_followed, current_model, wire_secrets
            current_model = request_model_from_body(current_body)
            wire_secrets = http_security.collect_secrets(
                secrets,
                http_security.secrets_from_headers(wire_headers),
                http_security.secrets_from_target(path),
            )
            budget.body_in_hand = False
            budget.attempt_charged = False

            self._raise_if_stopped(cancel)
            # A custom sender is bound to the caller's connection. After a
            # cross-origin redirect, send() on this transport uses the new host.
            if sender is not None and self._redirect_origin is None:
                response = sender(method, path, current_body, wire_headers, cancel=cancel, status_callback=status_callback)
            else:
                response = self.send(
                    method,
                    path,
                    current_body,
                    wire_headers,
                    cancel=cancel,
                    status_callback=status_callback,
                )
            status = response.status
            if status in http_security.REDIRECT_STATUSES and redirects_followed < _MAX_REDIRECTS:
                # A CDN 301/302/307 is not a failure. Image URLs, TTS audio,
                # catalogs, and update checks follow Location. One hop
                # rewrites method/body, then loops. The retry budget is
                # for 429/503, not for a redirect the server asked for.
                current_url = self._absolute_url(path)
                hop = http_security.apply_redirect(
                    method,
                    current_body,
                    wire_headers,
                    current_url,
                    status,
                    (response.getheader("Location") or ""),
                )
                if hop is not None:
                    # The redirect body is discarded, so a short one loses nothing,
                    # but its connection cannot be reused.
                    try:
                        read_body(response)
                    except http.client.IncompleteRead:
                        self.close()
                    new_method, new_body, new_headers, new_origin, new_path, cross_origin = hop
                    if cross_origin:
                        self._redirect_origin = new_origin
                        self.close()
                    log.debug("Following HTTP %s to %s", status, new_origin + new_path)
                    method = new_method
                    wire_headers = new_headers
                    path = new_path
                    redirects_followed += 1
                    return "again", new_body

            if status not in ok_statuses:
                attempt = budget.charge_send(status=True)
                self.handle_http_status(
                    response,
                    request_body=current_body,
                    path=path,
                    retries_left=budget.sends_left,
                    emitted_any=False,
                    cancel=cancel,
                    status_callback=status_callback,
                    attempt=attempt,
                    secrets=wire_secrets,
                    observe_http_error=observe_http_error,
                    error_source=error_source,
                )
                if on_retry is not None:
                    on_retry()
                return "again", current_body

            budget.clear_pacing_gap_when_unspent(current_model)
            raw = read_body(response)
            budget.body_in_hand = True
            if after_read is not None:
                after_read(response)
            parsed = parse_strict_json(raw) if parse_json else None
            return "done", HttpResult(
                status=status,
                body=raw,
                content_type=response.getheader("Content-Type") or "",
                parsed=parsed,
            )

        try:
            return budget.run_with_retries(body, dispatch, on_connection_error)
        finally:
            if self._redirect_origin is not None:
                self._redirect_origin = None
                self.close()

    def stream(
        self,
        method: str,
        path: str,
        body: Any,
        headers: dict[str, str],
        consume: Callable[[Any, RetryBudget], str | None],
        *,
        cancel: SendCancellation | None = None,
        status_callback: Callable[[str], None] | None = None,
        secrets: list[str] | None = None,
        on_bad_request: Callable[[bytes, BaseException], bytes | None] | None = None,
    ) -> str | None:
        """SSE streaming with the shared retry loop; dispatch lives on the transport like ``exchange``.

        Builds the ``RetryBudget``. Stop raises ``stopped_error()``; ``_run_streaming_loop`` maps that to finish reason ``stop``.
        ``consume``'s return value passes through, including a model finish_reason of ``stop``.
        Connection and HTTP error text is redacted with *secrets*, the credential headers, and the path's credentials, as in ``exchange``.
        """
        budget = RetryBudget(
            self,
            cancel=cancel,
            status_callback=status_callback,
            on_bad_request=on_bad_request,
        )
        current_model: str | None = None
        wire_secrets = http_security.collect_secrets(
            secrets,
            http_security.secrets_from_headers(headers),
            http_security.secrets_from_target(path),
        )

        def on_connection_error(err: Exception) -> None:
            budget.connection_outcome(
                err,
                fatal=budget.emitted_any,
                attempt_charged=budget.attempt_charged,
                secrets=wire_secrets,
                path=path,
                model=current_model,
                retry_log_message="Retrying streaming request on fresh connection",
                close_on_fatal=True,
            )

        def dispatch(current_body: Any) -> tuple[Literal["again", "done"], Any]:
            nonlocal current_model
            if budget.stopped():
                self.close()
                raise stopped_error()

            current_model = request_model_from_body(current_body)
            budget.attempt_charged = False

            response = self.send(
                method,
                path,
                current_body,
                headers,
                cancel=cancel,
                status_callback=status_callback,
            )
            if response.status != 200:
                attempt = budget.charge_send(status=True)
                self.handle_http_status(
                    response,
                    request_body=current_body,
                    path=path,
                    retries_left=budget.sends_left,
                    emitted_any=budget.emitted_any,
                    cancel=cancel,
                    status_callback=status_callback,
                    attempt=attempt,
                    secrets=wire_secrets,
                    observe_http_error=None,
                )
                return "again", current_body

            budget.clear_pacing_gap_when_unspent(current_model)

            try:
                res = consume(response, budget)
                return "done", res
            except StreamOverload:
                if budget.emitted_any or budget.sends_left <= 0:
                    raise
                attempt = budget.charge_send(status=False)
                delay = backoff_delay_sec(attempt=attempt)
                self._wait_before_retry(delay, model=current_model, cancel=cancel, status_callback=status_callback)
                return "again", current_body

        return budget.run_with_retries(body, dispatch, on_connection_error)

    def handle_connection_error(
        self,
        err: Exception,
        *,
        path: str,
        retries_left: int,
        retry_log_message: str,
        cancel: SendCancellation | None = None,
        status_callback: Callable[[str], None] | None = None,
        attempt: int = 1,
        model: str | None = None,
        secrets: list[str] | None = None,
    ) -> None:
        """Close failed connections and decide whether a request should retry."""
        # Stop closes the socket, which looks like a broken pipe. Check
        # cancel before log.error so a user cancel is debug, not ERROR.
        if is_cancelled(cancel):
            log.debug("Connection closed by user stop")
            self.close()
            raise stopped_error()
        log.error("Connection error, closing: %s", http_security.redact_secrets(str(err), secrets))
        self.close()
        if retries_left > 0 and enable_local_unverified(self._endpoint_parts()[1], err):
            # Immediate reopen: TLS mode just changed; do not add backoff.
            return

        err_msg = http_security.redact_secrets(format_error_message(err), secrets)
        if retries_left > 0:
            log.warning(retry_log_message)
            delay = backoff_delay_sec(attempt=attempt)
            # ``_wait_before_retry`` stores the backoff under pacing_key, not the host alone.
            # An OpenRouter ``:free`` failure would otherwise slow paid traffic on that host and leave ``:free`` unpaced.
            self._wait_before_retry(delay, model=model, cancel=cancel, status_callback=status_callback)
            return
        log.error("Connection retry failed: %s", err_msg)
        raise NetworkError(err_msg, code="CONNECTION_ERROR", details={"url": path}) from err

    def _read_bounded_response(
        self,
        response: Any,
        *,
        max_bytes: int,
        cancel: SendCancellation | None = None,
    ) -> bytes:
        """Read *response* in 64 KiB chunks up to *max_bytes* using the socket's read timeout."""
        # Check Content-Length first when provided by server
        cl = response.getheader("Content-Length")
        if cl is not None:
            try:
                if int(cl) > max_bytes:
                    self.close()
                    raise NetworkError(f"HTTP response exceeded {max_bytes} bytes", code="HTTP_ERROR")
            except ValueError:
                pass

        chunks: list[bytes] = []
        total = 0
        while True:
            self._raise_if_stopped(cancel)
            chunk = response.read(65536)

            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                self.close()
                raise NetworkError(f"HTTP response exceeded {max_bytes} bytes", code="HTTP_ERROR")
            chunks.append(chunk)
        # http.client returns b"" on early EOF for bounded read(amt) instead of
        # raising IncompleteRead, leaving the unread byte count in response.length.
        if response.length:
            raise http.client.IncompleteRead(b"".join(chunks), response.length)
        return b"".join(chunks)
