import datetime
import email.utils
import ssl
import time
from typing import Any
from unittest.mock import patch

from plugin.framework.client.errors import (
    _structured_error_is_overload,
    _text_is_overload,
    stream_error_is_overload,
)
from plugin.framework.client import request_controls
from plugin.framework.send_cancellation import SendCancellation

from plugin.framework.client.request_controls import (
    OPENROUTER_FREE_MIN_GAP_SEC,
    RequestPacer,
    _reserve_host_send_slot,
    backoff_delay_sec,
    clear_host_gap,
    emit_retry_status,
    enable_local_unverified,
    mark_host_sent,
    pacing_key,
    parse_retry_after,
    parse_retry_after_ms,
    remember_host_gap,
    request_model_from_body,
    reset_host_pacing_for_tests,
    reset_local_unverified_hosts_for_tests,
    retry_after_exceeds_cap,
    rollback_host_gap,
    ssl_mode_for,
    wait_abortable,
    wait_host_gap,
)
from plugin.tests.testing_utils import cancelled_scope


def _remaining(key: str, now: Any = None) -> float:
    current = (now or time.monotonic)()
    with request_controls._host_gap_lock:
        gap = request_controls._host_gap_sec.get(key, 0.0)
        if key.endswith(":free"):
            gap = max(gap, OPENROUTER_FREE_MIN_GAP_SEC)
        last = request_controls._host_last_sent.get(key)
    if gap <= 0 or last is None:
        return 0.0
    return max(0.0, gap - (current - last))


def setup_function() -> None:
    reset_host_pacing_for_tests()
    reset_local_unverified_hosts_for_tests()


def test_request_pacer_sleeps_for_back_to_back_sends():
    sleeps: list[float] = []
    pacer = RequestPacer()

    with (
        patch("plugin.framework.client.request_controls.time.monotonic", return_value=1000.0),
        patch("plugin.framework.client.request_controls.time.sleep", side_effect=sleeps.append),
    ):
        pacer.wait_before_send()
        pacer.mark_sent()
        pacer.wait_before_send()

    assert sleeps == [0.05]


def test_local_https_certificate_fallback_only_enables_for_local_cert_errors():
    assert ssl_mode_for("https", "localhost") == "verified"
    assert ssl_mode_for("https", "api.openai.com") == "verified"
    assert enable_local_unverified("localhost", ssl.SSLCertVerificationError("self-signed certificate")) is True
    assert ssl_mode_for("https", "localhost") == "unverified"
    assert ssl_mode_for("https", "api.openai.com") == "verified"

    assert enable_local_unverified("api.openai.com", ssl.SSLCertVerificationError("self-signed certificate")) is False
    assert enable_local_unverified("localhost", OSError("connection reset")) is False
    assert ssl_mode_for("http", "localhost") == "plain"
    # The next client must not pay the failed handshake again.
    assert ssl_mode_for("https", "localhost") == "unverified"
    # A dotless name is not local. Search-domain names must stay verified.
    assert enable_local_unverified("ollama-box", ssl.SSLCertVerificationError("self-signed certificate")) is False
    assert ssl_mode_for("https", "ollama-box") == "verified"


def test_parse_retry_after_seconds_and_http_date():
    assert parse_retry_after("2") == 2.0
    assert parse_retry_after(" 1.5 ") == 1.5
    assert parse_retry_after(None) is None
    assert parse_retry_after("not-a-date") is None

    future = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=8)
    header = email.utils.format_datetime(future, usegmt=True)
    delay = parse_retry_after(header)
    assert delay is not None
    assert 6.0 < delay < 10.0


def test_backoff_honors_retry_after_floor_with_zero_jitter():
    # OpenClaw: Retry-After ceils to avoid undercutting the hint even at roll 0.
    with patch("plugin.framework.client.request_controls.random.random", return_value=0.0):
        delay = backoff_delay_sec(attempt=1, retry_after_sec=1.0001)
    assert delay == 1.001


def test_backoff_without_retry_after_grows_with_attempt():
    with patch("plugin.framework.client.request_controls.random.random", return_value=0.0):
        d1 = backoff_delay_sec(attempt=1)
        d2 = backoff_delay_sec(attempt=2)
    assert d1 == 0.3
    assert d2 == 0.6


def test_backoff_over_cap_retry_after_spreads_downward():
    with patch("plugin.framework.client.request_controls.random.random", return_value=0.0):
        delay = backoff_delay_sec(attempt=1, retry_after_sec=100.0)
    assert delay == 15.0


def test_wait_abortable_stops_without_sleeping_remainder():
    sleeps: list[float] = []
    scope = SendCancellation()
    calls = {"n": 0}

    def sleeper(delay: float) -> None:
        sleeps.append(delay)
        calls["n"] += 1
        if calls["n"] >= 3:
            scope.cancel()

    times = iter([0.0, 0.0, 0.0, 0.0])
    ok = wait_abortable(
        10.0,
        scope,
        sleep=sleeper,
        monotonic=lambda: next(times),
        chunk_sec=0.05,
    )
    assert ok is False
    assert sleeps == [0.05, 0.05, 0.05]


def test_openrouter_free_pacing_key_covers_suffix_and_auto_router():
    assert pacing_key("openrouter.ai", "openai/gpt-oss-120b", openrouter=True) == "openrouter.ai"
    assert pacing_key("openrouter.ai", "deepseek/deepseek-r1:free", openrouter=True) == "openrouter.ai:free"
    assert pacing_key("openrouter.ai", "openrouter/free", openrouter=True) == "openrouter.ai:free"
    assert pacing_key("openrouter.ai", "deepseek/deepseek-r1:free") == "openrouter.ai"
    assert pacing_key("openrouter.ai", "openai/gpt-oss-120b") == "openrouter.ai"
    assert pacing_key("localhost", "llama3:free", port=11434) == "localhost:11434"
    assert pacing_key("api.openai.com", "x:free", port=443) == "api.openai.com:443"
    assert pacing_key("openrouter.ai", "x:free", port=443, openrouter=True) == "openrouter.ai:443:free"
    assert pacing_key("::1", "m", port=11434) == "[::1]:11434"


def test_openrouter_free_floor_survives_clear_and_yields_to_larger_429():
    clock = {"t": 100.0}

    def now() -> float:
        return clock["t"]

    key = pacing_key("openrouter.ai", "openrouter/free", openrouter=True)
    assert key == "openrouter.ai:free"
    mark_host_sent(key, monotonic=now)
    clock["t"] = 101.0
    assert _remaining(key, now) == OPENROUTER_FREE_MIN_GAP_SEC - 1.0
    remember_host_gap(key, 10.0)
    assert _remaining(key, now) == 9.0
    clear_host_gap(key)
    assert _remaining(key, now) == OPENROUTER_FREE_MIN_GAP_SEC - 1.0
    clear_host_gap("openrouter.ai")
    assert _remaining("openrouter.ai", now) == 0.0


def test_free_pacing_not_seeded_off_openrouter():
    key = pacing_key("localhost", "llama3:free", port=11434)
    assert key == "localhost:11434"
    assert _remaining(key) == 0.0


def test_request_model_from_body_reads_model_field():
    assert request_model_from_body(b'{"model": "openrouter/free"}') == "openrouter/free"
    assert request_model_from_body('{"model": "foo:free"}') == "foo:free"
    assert request_model_from_body(b"not-json") is None
    assert request_model_from_body(bytearray(b'{"model": "x"}')) is None


def test_host_gap_claims_do_not_both_see_zero_wait():
    """Two jobs must not both observe a zero gap and send together."""
    remember_host_gap("example.com", 5.0)
    mark_host_sent("example.com", monotonic=lambda: 100.0)
    first = _reserve_host_send_slot("example.com", monotonic=lambda: 100.0)[0]
    second = _reserve_host_send_slot("example.com", monotonic=lambda: 100.0)[0]
    assert first == 5.0
    assert second == 10.0
    # The later reservation must survive the first job recording its real send.
    mark_host_sent("example.com", monotonic=lambda: 105.0)
    # 105 is earlier than the second reservation (110). A third caller still waits.
    assert _remaining("example.com", lambda: 105.0) == 10.0


def test_host_gap_is_sticky_until_first_try_success():
    clock = {"t": 100.0}

    def now() -> float:
        return clock["t"]

    assert _remaining("localhost", now) == 0.0
    mark_host_sent("localhost", monotonic=now)
    remember_host_gap("localhost", 5.0)
    clock["t"] = 102.0
    assert _remaining("localhost", now) == 3.0
    remember_host_gap("localhost", 2.0)
    assert _remaining("localhost", now) == 3.0
    clear_host_gap("localhost")
    assert _remaining("localhost", now) == 0.0


def test_emit_retry_status_skips_none():
    emit_retry_status(None, 1.0)
    seen: list[str] = []
    emit_retry_status(seen.append, 0.3)
    emit_retry_status(seen.append, 1.6)
    assert len(seen) == 2
    assert "0.3s" in seen[0]
    assert "2s" in seen[1]


def test_parse_retry_after_ms():
    assert parse_retry_after_ms("1500") == 1.5
    assert parse_retry_after_ms("0") == 0.0
    assert parse_retry_after_ms(None) is None
    assert parse_retry_after_ms("") is None
    assert parse_retry_after_ms("nope") is None
    assert parse_retry_after_ms("-5") is None


def test_retry_after_exceeds_cap():
    assert not retry_after_exceeds_cap(None)
    assert not retry_after_exceeds_cap(30)
    assert not retry_after_exceeds_cap(30.0)
    assert retry_after_exceeds_cap(30.1)
    assert retry_after_exceeds_cap(120)


def test_wait_host_gap_stop_rolls_back_reservation():
    remember_host_gap("localhost", 5.0)
    mark_host_sent("localhost", monotonic=lambda: 100.0)
    assert wait_host_gap("localhost", cancelled_scope(), monotonic=lambda: 100.0) is False
    assert _reserve_host_send_slot("localhost", monotonic=lambda: 100.0)[0] == 5.0


def test_wait_host_gap_stop_does_not_clobber_later_claim():
    remember_host_gap("localhost", 5.0)
    mark_host_sent("localhost", monotonic=lambda: 100.0)
    first_wait = _reserve_host_send_slot("localhost", monotonic=lambda: 100.0)[0]
    assert first_wait == 5.0
    assert wait_host_gap("localhost", cancelled_scope(), monotonic=lambda: 100.0) is False
    assert _remaining("localhost", lambda: 100.0) == 10.0


def test_wait_host_gap_status_callback():
    key = pacing_key("openrouter.ai", "openrouter/free", openrouter=True)
    mark_host_sent(key, monotonic=lambda: 100.0)
    seen: list[str] = []
    # Key has 3s floor, 1s has elapsed, remaining is 2s.
    wait_host_gap(key, cancelled_scope(), status_callback=seen.append, monotonic=lambda: 101.0)
    assert len(seen) == 1
    assert "2s" in seen[0]

    # Learned 10s gap on a busy host (exceeds free floor)
    remember_host_gap("busy.ai", 10.0)
    mark_host_sent("busy.ai", monotonic=lambda: 100.0)
    seen_busy: list[str] = []
    wait_host_gap("busy.ai", cancelled_scope(), status_callback=seen_busy.append, monotonic=lambda: 101.0)
    assert len(seen_busy) == 1
    assert "9s" in seen_busy[0]


def test_overload_detection_prefers_code_and_word_boundary():
    """429/503 inside a larger number is not overload. A structured code is."""
    assert stream_error_is_overload({"error": {"message": "Requested 4290 tokens"}}) is False
    assert stream_error_is_overload({"error": {"message": "code 5031"}}) is False
    assert stream_error_is_overload({"error": {"code": "context_length_exceeded", "message": "Requested 4290 tokens"}}) is False
    assert stream_error_is_overload({"error": {"message": "HTTP 429"}}) is True
    assert stream_error_is_overload({"error": {"message": "status 503"}}) is True
    assert stream_error_is_overload({"error": {"code": 429, "message": "slow down"}}) is True
    assert stream_error_is_overload({"error": {"code": "503", "message": "down"}}) is True
    assert stream_error_is_overload({"error": {"type": "overloaded_error", "message": "Overloaded"}}) is True
    assert stream_error_is_overload({"error": {"code": "rate_limit_exceeded", "message": "slow down"}}) is True
    assert stream_error_is_overload({"error": {"message": "limit is 503 tokens"}}) is False
    assert _text_is_overload("limit is 503 tokens") is False
    assert _text_is_overload('{"error": {"code": 429, "message": "rate limit reached"}}') is True
    assert _text_is_overload('{"error": {"code": 503, "message": "down"}}') is True
    assert _text_is_overload('{"error": {"code": 400, "message": "limit is 503 tokens"}}') is False


class TestOverloadDetection:
    """Overload detection prefers HTTP status / structured error code over text fallback."""

    def test_text_is_overload_bare_503_tokens_not_overload(self):
        assert _text_is_overload("limit is 503 tokens") is False
        assert _text_is_overload("context limit is 503 tokens") is False
        assert _text_is_overload("Requested 4290 tokens") is False
        assert _text_is_overload("code 5031") is False

    def test_text_is_overload_http_status_detected(self):
        assert _text_is_overload("HTTP 429") is True
        assert _text_is_overload("status 503") is True
        assert _text_is_overload("HTTP 529") is True
        assert _text_is_overload("status 529") is True
        assert _text_is_overload("HTTP status 429") is True
        assert _text_is_overload("error code 503") is True
        assert _text_is_overload("limit is 529 tokens") is False

    def test_text_is_overload_phrases_detected(self):
        assert _text_is_overload("Server is overloaded, try again later") is True
        assert _text_is_overload("Rate limit exceeded") is True
        assert _text_is_overload("Too Many Requests") is True
        assert _text_is_overload("Service Unavailable") is True

    def test_text_is_overload_openrouter_json_body(self):
        # OpenRouter error.code in body string
        assert _text_is_overload('{"error": {"code": 429, "message": "Provider rate limit reached"}}') is True
        assert _text_is_overload('{"error": {"code": 503, "message": "Service temporarily unavailable"}}') is True
        assert _text_is_overload('{"error": {"code": 400, "message": "limit is 503 tokens"}}') is False

    def test_structured_error_is_overload(self):
        assert _structured_error_is_overload({"error": {"code": 429}}) is True
        assert _structured_error_is_overload({"error": {"code": 503}}) is True
        assert _structured_error_is_overload({"error": {"type": "overloaded_error"}}) is True
        assert _structured_error_is_overload({"error": {"code": "rate_limit_exceeded"}}) is True
        assert _structured_error_is_overload({"error": {"code": 400, "message": "limit is 503 tokens"}}) is False
        assert stream_error_is_overload({"error": {"message": "limit is 503 tokens"}}) is False


def test_retry_budget_charge_send():
    from unittest.mock import MagicMock

    from plugin.framework.client.request_controls import RETRY_MAX_ATTEMPTS, RetryBudget

    budget = RetryBudget(MagicMock())
    assert budget.charge_send(status=True) == 1
    assert budget.sends_left == RETRY_MAX_ATTEMPTS - 1
    assert budget.attempt_charged is True
    assert budget.charge_send(status=False) == 2
    assert budget.attempt_charged is True


def test_rollback_host_gap_restores_previous_gap():
    assert remember_host_gap("h", 5.0) == (5.0, 0.0)
    change = remember_host_gap("h", 10.0)
    assert change == (10.0, 5.0)
    rollback_host_gap("h", *change)
    mark_host_sent("h", monotonic=lambda: 100.0)
    assert wait_host_gap("h", cancelled_scope(), monotonic=lambda: 100.0) is False
    assert wait_host_gap("h", cancelled_scope(), monotonic=lambda: 105.0) is True


def test_rollback_host_gap_keeps_newer_higher_gap():
    remember_host_gap("h", 5.0)
    change = remember_host_gap("h", 10.0)
    assert change is not None
    remember_host_gap("h", 20.0)
    rollback_host_gap("h", *change)
    mark_host_sent("h", monotonic=lambda: 100.0)
    assert wait_host_gap("h", cancelled_scope(), monotonic=lambda: 115.0) is False


def test_retry_budget_refunds_sends_left_on_effort_400():
    from plugin.framework.client.errors import NetworkError
    from plugin.framework.client.request_controls import RETRY_MAX_ATTEMPTS, RetryBudget

    class _DummyTransport:
        pass

    calls = {"n": 0}
    budget = RetryBudget(
        _DummyTransport(),  # type: ignore[arg-type]
        on_bad_request=lambda raw, _exc: b'{"effort":"low"}' if raw == b'{"effort":"high"}' else b'{}',
    )

    def dispatch(body: bytes):
        calls["n"] += 1
        if calls["n"] <= 2:
            budget.charge_send(status=True)
            raise NetworkError("unsupported effort", code="HTTP_ERROR", details={"status": 400})
        return "done", body

    result = budget.run_with_retries(b'{"effort":"high"}', dispatch, lambda _e: None)
    assert result == b"{}"
    assert budget.sends_left == RETRY_MAX_ATTEMPTS
