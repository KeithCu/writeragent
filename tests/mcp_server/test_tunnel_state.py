"""Unit and contract verification tests for the MCP Tunnel pure FSM (tunnel_state.py)."""

import dataclasses

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import deal
from plugin.framework.deal_shim import DEAL_MAX_RETRY
from plugin.mcp_server.tunnel_state import (
    STABLE_CONNECTION_SECONDS,
    CancelRetryTimerEffect,
    NotifyUrlAcquiredEffect,
    ScheduleRetryTimerEffect,
    StartProcessEffect,
    TerminateProcessEffect,
    TunnelEvent,
    TunnelEventKind,
    TunnelState,
    TunnelStatus,
    compute_backoff_delay,
    next_state,
)
from tests.harness.strip_bundle import deal_pre_present


def test_compute_backoff_delay_exponential_progression():
    assert compute_backoff_delay(0) == 1.0
    assert compute_backoff_delay(1) == 2.0
    assert compute_backoff_delay(2) == 4.0
    assert compute_backoff_delay(3) == 8.0
    assert compute_backoff_delay(4) == 16.0
    assert compute_backoff_delay(5) == 30.0  # Capped at max_backoff (30.0)
    assert compute_backoff_delay(DEAL_MAX_RETRY) == 30.0


def test_compute_backoff_delay_overflow_pre_fails_closed():
    if not deal_pre_present(compute_backoff_delay):
        pytest.skip("@deal.pre stripped in release bundle")
    with pytest.raises(deal.PreContractError):
        compute_backoff_delay(DEAL_MAX_RETRY + 1)


def test_compute_backoff_delay_custom_parameters():
    assert compute_backoff_delay(0, initial=0.5, factor=3.0, max_backoff=10.0) == 0.5
    assert compute_backoff_delay(1, initial=0.5, factor=3.0, max_backoff=10.0) == 1.5
    assert compute_backoff_delay(2, initial=0.5, factor=3.0, max_backoff=10.0) == 4.5
    assert compute_backoff_delay(3, initial=0.5, factor=3.0, max_backoff=10.0) == 10.0


def test_start_requested_transition():
    state = TunnelState()
    event = TunnelEvent(
        TunnelEventKind.START_REQUESTED,
        {"port": 19000, "provider": "ngrok", "provider_token": "secret-tok", "max_retries": 4},
    )
    tr = next_state(state, event)

    assert tr.state.status == TunnelStatus.STARTING
    assert tr.state.port == 19000
    assert tr.state.provider == "ngrok"
    assert tr.state.provider_token == "secret-tok"
    assert tr.state.max_retries == 4
    assert tr.state.desired_running is True
    assert tr.state.retry_count == 0
    assert tr.state.last_error is None

    effects = tr.effects
    assert any(isinstance(e, CancelRetryTimerEffect) for e in effects)
    term = [e for e in effects if isinstance(e, TerminateProcessEffect)][0]
    # Default state provider is cloudflare; the effect must name that, not ngrok.
    # post_stop runs after state.provider has already been replaced.
    assert term.provider == "cloudflare"
    start_eff = [e for e in effects if isinstance(e, StartProcessEffect)][0]
    assert start_eff.port == 19000
    assert start_eff.provider == "ngrok"
    assert start_eff.provider_token == "secret-tok"


def test_start_requested_empty_port_keeps_state_defaults():
    state = TunnelState(port=18765, max_retries=5)
    event = TunnelEvent(TunnelEventKind.START_REQUESTED, {"port": "", "max_retries": ""})
    tr = next_state(state, event)
    assert tr.state.port == 18765
    assert tr.state.max_retries == 5


def test_start_requested_terminate_names_provider_being_left():
    """Tailscale → other must reset Funnel for tailscale, not the new provider."""
    state = TunnelState(status=TunnelStatus.CONNECTED, provider="tailscale", port=18765, desired_running=True, public_url="https://node.ts.net")
    event = TunnelEvent(TunnelEventKind.START_REQUESTED, {"port": 19000, "provider": "cloudflare", "provider_token": ""})
    tr = next_state(state, event)
    assert tr.state.provider == "cloudflare"
    assert tr.state.port == 19000
    term = [e for e in tr.effects if isinstance(e, TerminateProcessEffect)][0]
    assert term.provider == "tailscale"
    assert term.port == 18765


def test_start_requested_terminate_carries_old_port_on_port_change():
    """Port change must carry old port in TerminateProcessEffect for Funnel off."""
    state = TunnelState(status=TunnelStatus.CONNECTED, provider="tailscale", port=18765, desired_running=True)
    event = TunnelEvent(TunnelEventKind.START_REQUESTED, {"port": 19000, "provider": "tailscale", "provider_token": ""})
    tr = next_state(state, event)
    assert tr.state.port == 19000
    term = [e for e in tr.effects if isinstance(e, TerminateProcessEffect)][0]
    assert term.provider == "tailscale"
    assert term.port == 18765


def test_url_acquired_transition():
    state = TunnelState(status=TunnelStatus.STARTING, provider="cloudflare", desired_running=True, retry_count=3)
    event = TunnelEvent(TunnelEventKind.URL_ACQUIRED, {"url": "https://quick.trycloudflare.com"})
    tr = next_state(state, event)

    assert tr.state.status == TunnelStatus.CONNECTED
    assert tr.state.public_url == "https://quick.trycloudflare.com"
    assert tr.state.retry_count == 3
    assert tr.state.last_error is None

    notify_eff = [e for e in tr.effects if isinstance(e, NotifyUrlAcquiredEffect)][0]
    assert notify_eff.provider == "cloudflare"
    assert notify_eff.url == "https://quick.trycloudflare.com"


def test_process_exited_triggers_exponential_backoff_reconnect():
    state = TunnelState(
        status=TunnelStatus.CONNECTED,
        provider="cloudflare",
        public_url="https://quick.trycloudflare.com",
        desired_running=True,
        retry_count=0,
        max_retries=5,
    )
    event = TunnelEvent(TunnelEventKind.PROCESS_EXITED, {"rc": 1})
    tr = next_state(state, event)

    assert tr.state.status == TunnelStatus.RECONNECTING
    assert tr.state.public_url is None
    assert tr.state.retry_count == 1
    assert "reconnecting (attempt 1/5 in 1.0s)" in (tr.state.last_error or "")

    sched_eff = [e for e in tr.effects if isinstance(e, ScheduleRetryTimerEffect)][0]
    assert sched_eff.delay_seconds == 1.0
    assert sched_eff.attempt == 1
    assert sched_eff.max_retries == 5


def test_process_exited_sequential_backoff_steps():
    state = TunnelState(
        status=TunnelStatus.STARTING,
        provider="bore",
        desired_running=True,
        retry_count=1,
        max_retries=5,
    )
    # Second retry attempt -> delay 2.0s
    tr = next_state(state, TunnelEvent(TunnelEventKind.PROCESS_EXITED, {"rc": 1}))
    assert tr.state.status == TunnelStatus.RECONNECTING
    assert tr.state.retry_count == 2
    sched_eff = [e for e in tr.effects if isinstance(e, ScheduleRetryTimerEffect)][0]
    assert sched_eff.delay_seconds == 2.0

    # Third retry attempt -> delay 4.0s
    tr2 = next_state(tr.state, TunnelEvent(TunnelEventKind.PROCESS_EXITED, {"rc": 1}))
    assert tr2.state.status == TunnelStatus.RECONNECTING
    assert tr2.state.retry_count == 3
    sched_eff2 = [e for e in tr2.effects if isinstance(e, ScheduleRetryTimerEffect)][0]
    assert sched_eff2.delay_seconds == 4.0


def test_process_exited_exhausts_max_retries():
    state = TunnelState(
        status=TunnelStatus.STARTING,
        provider="ngrok",
        desired_running=True,
        retry_count=4,
        max_retries=4,
    )
    event = TunnelEvent(TunnelEventKind.PROCESS_EXITED, {"rc": 2})
    tr = next_state(state, event)

    assert tr.state.status == TunnelStatus.FAILED
    assert tr.state.desired_running is False
    assert "failed to reconnect after 4 attempts (code 2)" in (tr.state.last_error or "")
    assert not any(isinstance(e, ScheduleRetryTimerEffect) for e in tr.effects)
    # Funnel/serve config outlives the process. Giving up must reset the
    # provider that owned the session, same as stop/switch.
    term = [e for e in tr.effects if isinstance(e, TerminateProcessEffect)]
    assert len(term) == 1
    assert term[0].provider == "ngrok"
    assert term[0].port == 18765


def test_process_exited_auth_error_fails_immediately_without_retry():
    state = TunnelState(
        status=TunnelStatus.STARTING,
        provider="ngrok",
        desired_running=True,
        retry_count=0,
        max_retries=5,
    )
    event = TunnelEvent(
        TunnelEventKind.PROCESS_EXITED,
        {"rc": 1, "auth_error": "ngrok authtoken required or invalid"},
    )
    tr = next_state(state, event)

    assert tr.state.status == TunnelStatus.FAILED
    assert tr.state.desired_running is False
    assert tr.state.last_error == "ngrok authtoken required or invalid"
    assert not any(isinstance(e, ScheduleRetryTimerEffect) for e in tr.effects)
    term = [e for e in tr.effects if isinstance(e, TerminateProcessEffect)]
    assert len(term) == 1
    assert term[0].provider == "ngrok"
    assert term[0].port == 18765


def test_retry_timer_expired_starts_process_when_desired_running():
    state = TunnelState(
        status=TunnelStatus.RECONNECTING,
        port=18765,
        provider="cloudflare",
        provider_token="cf-tok",
        desired_running=True,
        retry_count=2,
    )
    event = TunnelEvent(TunnelEventKind.RETRY_TIMER_EXPIRED)
    tr = next_state(state, event)

    assert tr.state.status == TunnelStatus.STARTING
    start_eff = [e for e in tr.effects if isinstance(e, StartProcessEffect)][0]
    assert start_eff.port == 18765
    assert start_eff.provider == "cloudflare"
    assert start_eff.provider_token == "cf-tok"


def test_retry_timer_expired_ignored_when_not_desired_running():
    state = TunnelState(
        status=TunnelStatus.STOPPED,
        desired_running=False,
    )
    event = TunnelEvent(TunnelEventKind.RETRY_TIMER_EXPIRED)
    tr = next_state(state, event)

    assert tr.state.status == TunnelStatus.STOPPED
    assert len(tr.effects) == 0


def test_stop_requested_cleans_up_from_any_state():
    for initial_status in (
        TunnelStatus.STARTING,
        TunnelStatus.CONNECTED,
        TunnelStatus.RECONNECTING,
        TunnelStatus.FAILED,
    ):
        state = TunnelState(
            status=initial_status,
            public_url="https://active.example.com",
            desired_running=True,
            retry_count=3,
        )
        event = TunnelEvent(TunnelEventKind.STOP_REQUESTED)
        tr = next_state(state, event)

        assert tr.state.status == TunnelStatus.STOPPED
        assert tr.state.desired_running is False
        assert tr.state.public_url is None
        assert tr.state.retry_count == 0
        assert tr.state.last_error is None
        assert any(isinstance(e, CancelRetryTimerEffect) for e in tr.effects)
        term = [e for e in tr.effects if isinstance(e, TerminateProcessEffect)][0]
        assert term.provider == "cloudflare"
        assert term.port == 18765


# ── Hypothesis Property-Based Verification ─────────────────────────────


@given(
    retry_count=st.integers(min_value=0, max_value=DEAL_MAX_RETRY),
    initial=st.floats(min_value=0.1, max_value=10.0),
    factor=st.floats(min_value=1.0, max_value=5.0),
    max_backoff=st.floats(min_value=10.0, max_value=300.0),
)
@settings(max_examples=50)
def test_hypothesis_compute_backoff_delay_invariants(retry_count, initial, factor, max_backoff):
    delay = compute_backoff_delay(retry_count, initial, factor, max_backoff)
    assert 0 <= delay <= max_backoff
    if retry_count == 0:
        assert delay == min(initial, max_backoff)


@given(
    event_kind=st.sampled_from(list(TunnelEventKind)),
    current_status=st.sampled_from(list(TunnelStatus)),
    retry_count=st.integers(min_value=0, max_value=10),
    desired_running=st.booleans(),
)
@settings(max_examples=100)
def test_hypothesis_state_transition_invariants(event_kind, current_status, retry_count, desired_running):
    state = TunnelState(
        status=current_status,
        retry_count=retry_count,
        desired_running=desired_running,
    )
    event = TunnelEvent(event_kind, {"rc": 1, "url": "https://test.example.com"})
    tr = next_state(state, event)

    # Invariant 1: Stop event always results in STOPPED and not desired_running
    if event_kind == TunnelEventKind.STOP_REQUESTED:
        assert tr.state.status == TunnelStatus.STOPPED
        assert not tr.state.desired_running

    # Invariant 2: URL acquired always results in CONNECTED and keeps retry_count
    if event_kind == TunnelEventKind.URL_ACQUIRED:
        assert tr.state.status == TunnelStatus.CONNECTED
        assert tr.state.retry_count == retry_count

    # Invariant 3: RECONNECTING state always has desired_running == True
    if tr.state.status == TunnelStatus.RECONNECTING:
        assert tr.state.desired_running is True


def test_state_repr_hides_provider_token():
    state = TunnelState(provider_token="secret-token")
    assert "secret-token" not in repr(state)
    assert state.provider_token == "secret-token"
    assert dataclasses.replace(state, provider_token="other").provider_token == "other"



def _connect_then_exit(state, connected_at, exited_at):
    state = next_state(state, TunnelEvent(TunnelEventKind.URL_ACQUIRED, {"url": "https://x.example.com", "now": connected_at})).state
    return next_state(state, TunnelEvent(TunnelEventKind.PROCESS_EXITED, {"rc": 1, "now": exited_at})).state


def test_quick_exit_tunnel_stops_after_max_retries():
    state = TunnelState(status=TunnelStatus.STARTING, desired_running=True, max_retries=3)
    t = 1000.0
    for attempt in range(1, 4):
        state = _connect_then_exit(state, t, t + 1.0)
        assert state.status == TunnelStatus.RECONNECTING
        assert state.retry_count == attempt
        state = next_state(state, TunnelEvent(TunnelEventKind.RETRY_TIMER_EXPIRED)).state
        t += 10.0
    state = _connect_then_exit(state, t, t + 1.0)
    assert state.status == TunnelStatus.FAILED
    assert state.desired_running is False


def test_stable_connection_resets_retry_counter():
    state = TunnelState(status=TunnelStatus.STARTING, desired_running=True, max_retries=3, retry_count=3)
    state = _connect_then_exit(state, 1000.0, 1000.0 + STABLE_CONNECTION_SECONDS)
    assert state.status == TunnelStatus.RECONNECTING
    assert state.retry_count == 1
    assert state.connected_at is None


def test_address_change_keeps_stable_connection_clock():
    """A later URL on the same process must not restart the 120 s stable clock."""
    state = TunnelState(status=TunnelStatus.STARTING, desired_running=True, max_retries=5, retry_count=5)
    state = next_state(state, TunnelEvent(TunnelEventKind.URL_ACQUIRED, {"url": "https://a.example.com", "now": 0.0})).state
    state = next_state(state, TunnelEvent(TunnelEventKind.URL_ACQUIRED, {"url": "https://b.example.com", "now": 3600.0})).state
    assert state.connected_at == 0.0
    state = next_state(state, TunnelEvent(TunnelEventKind.PROCESS_EXITED, {"rc": 1, "now": 3610.0})).state
    assert state.status == TunnelStatus.RECONNECTING
    assert state.retry_count == 1
