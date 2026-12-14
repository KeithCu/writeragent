# Offline tests for scripts/run_streaming_test.py. No network and no LibreOffice.

from __future__ import annotations

import json
from pathlib import Path

import pytest

from plugin.framework.client.model_fetcher import ENDPOINT_PRESETS
from plugin.framework.client.provider_detection import get_provider_from_endpoint
from plugin.framework.url_utils import normalize_endpoint_url
import scripts.run_streaming_test as probe

SENTINEL = "sk-super-secret-sentinel-9999"


def _preset(provider: str) -> probe.EndpointPreset:
    for preset in probe.builtin_presets():
        if preset.provider == provider:
            return preset
    raise AssertionError(provider)


def _reasons(provider: str, model: str | None) -> dict[str, str | None]:
    return {spec.name: reason for spec, reason in probe.select_case_plan(_preset(provider), model)}


def _forbid(*_args: object, **_kwargs: object) -> None:
    raise AssertionError("network or key read")


def _env_names() -> list[str]:
    return [var for group in probe.PROVIDER_ENV_VARS.values() for var in group]


def test_resolve_endpoints_acceptance_default() -> None:
    urls = {label: url for label, url in ENDPOINT_PRESETS}
    for raw in (None, ["acceptance"], ["Acceptance"]):
        got = probe.resolve_endpoints(raw)
        assert [preset.provider for preset in got] == list(probe.ACCEPTANCE_PROVIDERS)
        for preset in got:
            assert preset.url == urls[preset.label]
            assert get_provider_from_endpoint(preset.url) == preset.provider
            assert preset.normalized_url == normalize_endpoint_url(preset.url)


def test_resolve_endpoints_aliases_and_labels() -> None:
    expected = {
        "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
        "grok": "https://api.x.ai/v1",
        "claude": "https://api.anthropic.com/v1",
        "hf": "https://router.huggingface.co/v1",
        "nim": "https://integrate.api.nvidia.com/v1",
        "together": "https://api.together.xyz",
        "deepseek": "https://api.deepseek.com",
        "Google Gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
        "Together AI": "https://api.together.xyz",
        "X.ai (Grok)": "https://api.x.ai/v1",
    }
    for token, url in expected.items():
        got = probe.resolve_endpoints([token])
        assert len(got) == 1
        assert got[0].url == url
    combined = probe.resolve_endpoints(["deepseek,anthropic"])
    assert [preset.provider for preset in combined] == ["deepseek", "anthropic"]
    deduped = probe.resolve_endpoints(["gemini", "google", "Google Gemini"])
    assert [preset.provider for preset in deduped] == ["google"]


def test_resolve_endpoints_all() -> None:
    got = probe.resolve_endpoints(["all"])
    assert len(got) == len(ENDPOINT_PRESETS)
    for preset, (label, url) in zip(got, ENDPOINT_PRESETS):
        assert preset.label == label
        assert preset.url == url
        assert preset.provider == get_provider_from_endpoint(url)


def test_resolve_endpoints_unknown() -> None:
    with pytest.raises(ValueError, match="unknown endpoint"):
        probe.resolve_endpoints(["not-a-provider"])


def test_resolve_endpoints_url() -> None:
    custom = probe.resolve_endpoints(["https://llm.example.com/v1"])
    assert len(custom) == 1
    assert custom[0].url == "https://llm.example.com/v1"
    assert custom[0].provider == ""
    assert custom[0].normalized_url == normalize_endpoint_url(custom[0].url)
    assert custom[0].requires_key is False
    hosted = probe.resolve_endpoints(["https://api.deepseek.com"])
    assert hosted[0].provider == "deepseek"
    assert hosted[0].requires_key is True
    local = probe.resolve_endpoints(["http://127.0.0.1:11434"])
    assert local[0].provider == "ollama"
    assert local[0].requires_key is False
    assert len(probe.resolve_endpoints(["https://llm.example.com/v1", "https://llm.example.com/v1"])) == 1


def test_select_case_plan_image_vision() -> None:
    deepseek = _reasons("deepseek", "deepseek-flash")["user_image_input"]
    openrouter = _reasons("openrouter", "openai/gpt-oss-120b:nitro")["user_image_input"]
    together = _reasons("together", "MiniMaxAI/MiniMax-M3")["user_image_input"]
    assert deepseek and "deepseek-flash" in deepseek
    assert openrouter and "openai/gpt-oss-120b:nitro" in openrouter
    assert together and "MiniMaxAI/MiniMax-M3" in together
    assert _reasons("google", "gemini-3.1-flash-lite-preview")["user_image_input"] is None
    assert _reasons("anthropic", None)["user_image_input"] is None
    assert _reasons("deepseek", "custom-vision-override")["user_image_input"] is None


def test_select_case_plan_numeric_effort() -> None:
    for provider in ("deepseek", "openrouter", "together"):
        assert _reasons(provider, "m")["reasoning_effort_numeric"] is None
    for provider in ("anthropic", "google", "mistral", "xai"):
        reason = _reasons(provider, "m")["reasoning_effort_numeric"]
        assert reason is not None
    names = [spec.name for spec, _reason in probe.select_case_plan(_preset("deepseek"), "deepseek-flash")]
    assert len(names) == 10
    assert names.index("interleaved_thinking") < names.index("reasoning_effort_named")
    assert names.index("reasoning_effort_named") < names.index("reasoning_effort_numeric")


def test_select_case_plan_prefix_local() -> None:
    for provider in ("ollama", "lmstudio"):
        reason = _reasons(provider, None)["prefix_stability"]
        assert reason is not None
    for provider in probe.ACCEPTANCE_PROVIDERS:
        assert _reasons(provider, "m")["prefix_stability"] is None


def test_select_case_plan_case_filter() -> None:
    preset = _preset("deepseek")
    rows = probe.select_case_plan(preset, "deepseek-flash", selected_cases=["max_tokens_truncation", "interleaved_thinking", "interleaved_thinking"])
    assert [spec.name for spec, _reason in rows] == ["interleaved_thinking", "max_tokens_truncation"]
    with pytest.raises(ValueError, match="unknown case"):
        probe.select_case_plan(preset, "deepseek-flash", selected_cases=["nope"])


def test_load_writeragent_config_reads_comment_header(tmp_path: Path) -> None:
    path = tmp_path / "writeragent.json"
    path.write_text('// schema\n{"text_model": "from-file"}\n', encoding="utf-8")
    data, found = probe.load_writeragent_config(path)
    assert found == path
    assert data["text_model"] == "from-file"
    empty, missing = probe.load_writeragent_config(tmp_path / "missing.json")
    assert empty == {} and missing is None
    disabled, disabled_path = probe.load_writeragent_config(path, disable_config=True)
    assert disabled == {} and disabled_path is None
    folder = tmp_path / "profile"
    folder.mkdir()
    listed = folder / "writeragent.json"
    listed.write_text('{"endpoint": "https://api.deepseek.com"}', encoding="utf-8")
    searched, searched_path = probe.load_writeragent_config(candidates=[tmp_path / "nope.json", listed])
    assert searched_path == listed
    assert searched["endpoint"] == "https://api.deepseek.com"


def test_resolve_api_key_env_wins() -> None:
    preset = _preset("deepseek")
    config = {"api_keys_by_endpoint": {preset.normalized_url: "from-file"}}
    got = probe.resolve_api_key_for_preset(
        preset,
        env={"DEEPSEEK_API_KEY": " from-env "},
        config_data=config,
        secret_reader=_forbid,
        secret_locked=_forbid,
    )
    assert got.key == "from-env"
    assert got.source == "env:DEEPSEEK_API_KEY"
    assert got.missing_reason == ""


def test_resolve_api_key_plaintext_and_legacy_slot() -> None:
    preset = _preset("anthropic")
    legacy = preset.normalized_url + "/"
    assert legacy != preset.normalized_url
    assert normalize_endpoint_url(legacy) == preset.normalized_url
    got = probe.resolve_api_key_for_preset(
        preset,
        env={},
        config_data={"api_keys_by_endpoint": {legacy: "legacy-plain"}},
        secret_reader=_forbid,
        secret_locked=_forbid,
    )
    assert got.key == "legacy-plain"
    assert got.source == "writeragent.json"


def test_resolve_api_key_keystore_ref() -> None:
    preset = _preset("deepseek")
    ref = "keystore:ab12cd34"
    seen: list[str] = []

    def reader(name: str) -> str:
        seen.append(name)
        return "from-keystore"

    got = probe.resolve_api_key_for_preset(
        preset,
        env={},
        config_data={"api_keys_by_endpoint": {preset.normalized_url: ref}},
        secret_reader=reader,
        secret_locked=_forbid,
    )
    assert seen == [f"api_key:{preset.normalized_url}"]
    assert got.key == "from-keystore"
    assert got.source == "writeragent.json (keystore)"
    assert ref not in got.missing_reason


def test_resolve_api_key_locked() -> None:
    preset = _preset("google")
    ref = "keystore:00ff00aa"
    got = probe.resolve_api_key_for_preset(
        preset,
        env={},
        config_data={"api_keys_by_endpoint": {preset.normalized_url: ref}},
        secret_reader=lambda _name: None,
        secret_locked=lambda _name: True,
    )
    assert got.key == ""
    assert "keyring locked" in got.missing_reason
    assert preset.label in got.missing_reason
    assert ref not in got.missing_reason
    assert ref not in repr(got)


def test_resolve_api_key_local_and_missing() -> None:
    local = probe.resolve_api_key_for_preset(
        _preset("ollama"),
        env={},
        config_data={},
        secret_reader=_forbid,
        secret_locked=_forbid,
    )
    assert local.key == ""
    assert local.source == "local (no key required)"
    assert local.missing_reason == ""
    hosted = probe.resolve_api_key_for_preset(
        _preset("deepseek"),
        env={},
        config_data={},
        secret_reader=_forbid,
        secret_locked=_forbid,
    )
    assert hosted.key == ""
    assert "DeepSeek" in hosted.missing_reason
    assert "DEEPSEEK_API_KEY" in hosted.missing_reason
    assert "writeragent.json" in hosted.missing_reason


def test_resolve_model_precedence() -> None:
    deepseek = _preset("deepseek")
    anthropic = _preset("anthropic")

    def boom() -> list[str]:
        raise AssertionError("live fetch")

    model, source = probe.resolve_model_for_preset(deepseek, config_data={f"model_lru@{deepseek.url}": ["other"]}, live_model_fetcher=boom)
    assert model == "deepseek-flash"
    assert source == "default_models.py"
    model, source = probe.resolve_model_for_preset(deepseek, global_model="global-id")
    assert model == "global-id" and source == "cli (--model)"
    model, source = probe.resolve_model_for_preset(deepseek, global_model="global-id", model_overrides={"deepseek": "per-id"})
    assert model == "per-id" and source == "cli (--model)"
    global_model, per_provider = probe.parse_model_overrides(["gemini=gem-x", "bare-model", "grok=grok-x"])
    assert global_model == "bare-model"
    assert per_provider == {"google": "gem-x", "xai": "grok-x"}
    with pytest.raises(ValueError, match="unknown provider"):
        probe.parse_model_overrides(["not-a-provider=x"])
    model, source = probe.resolve_model_for_preset(
        anthropic,
        config_data={f"model_lru@{anthropic.normalized_url}": ["(Enter API Key to load models)", "claude-sonnet-4-5"]},
    )
    assert model == "claude-sonnet-4-5"
    assert source == "writeragent.json"
    model, source = probe.resolve_model_for_preset(anthropic, config_data={"endpoint": anthropic.url, "text_model": "claude-from-settings"})
    assert model == "claude-from-settings" and source == "writeragent.json"
    model, source = probe.resolve_model_for_preset(anthropic, live_model_fetcher=lambda: ["claude-live"])
    assert model == "claude-live" and source == "/v1/models"
    model, source = probe.resolve_model_for_preset(anthropic)
    assert model == "" and source == ""


def test_no_key_leak_repr_and_cli(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    resolution = probe.KeyResolution(SENTINEL, "env:DEEPSEEK_API_KEY", "")
    assert SENTINEL not in repr(resolution)
    captured = probe.CapturedRequest("POST", "/v1/chat/completions", b"{}", {"messages": []}, ["Content-Type"])
    assert SENTINEL not in repr(captured)

    def boom(*_args: object, **_kwargs: object) -> probe.CaseOutcome:
        raise RuntimeError(f"upstream echoed {SENTINEL}")

    for name in _env_names():
        monkeypatch.delenv(name, raising=False)
    # SENTINEL is registered for log redaction and stays in that process-global set
    # until the autouse fixture clears known secrets after this test.
    monkeypatch.setenv("DEEPSEEK_API_KEY", SENTINEL)
    monkeypatch.setattr(probe, "dispatch_case", boom)
    monkeypatch.setattr(probe, "fetch_available_models", _forbid)
    monkeypatch.setattr("plugin.framework.client.http_transport.LlmHttpTransport.send", _forbid)

    text_code = probe.main(["--no-config", "--endpoint", "deepseek"])
    text = capsys.readouterr()
    assert text_code == 1
    assert SENTINEL not in text.out + text.err
    assert "<redacted>" in text.out + text.err

    json_code = probe.main(["--no-config", "--endpoint", "deepseek", "--json"])
    dumped = capsys.readouterr()
    assert json_code == 1
    blob = dumped.out + dumped.err
    assert SENTINEL not in blob
    payload = json.loads(dumped.out)
    assert payload["matrix"]["deepseek"]["interleaved_thinking"]["status"] == "FAIL"
    assert SENTINEL not in json.dumps(payload)


def _canon(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _byte(prev: object, curr: object) -> int:
    raw_prev = _canon(prev)
    raw_curr = _canon(curr)
    limit = min(len(raw_prev), len(raw_curr))
    for index in range(limit):
        if raw_prev[index] != raw_curr[index]:
            return index
    return limit


def test_compare_request_prefix_stable_append() -> None:
    prev = {"tools": [{"type": "function"}], "system": "rules", "messages": [{"role": "user", "content": "a"}]}
    curr = {
        "tools": [{"type": "function"}],
        "system": "rules",
        "messages": [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}],
        "max_tokens": 32,
    }
    diff = probe.compare_request_prefix(prev, curr)
    assert diff.stable is True
    assert diff.shared_messages == 1
    assert diff.prev_bytes == diff.curr_bytes
    assert diff.first_diff_section == ""


def test_compare_request_prefix_message_byte() -> None:
    prev_message = {"role": "user", "content": "hello"}
    curr_message = {"role": "user", "content": "hallo"}
    prev = {"messages": [{"role": "user", "content": "aa"}, prev_message]}
    curr = {"messages": [{"role": "user", "content": "aa"}, curr_message]}
    diff = probe.compare_request_prefix(prev, curr)
    assert diff.stable is False
    assert diff.first_diff_section == "messages[1]"
    assert diff.first_diff_byte == _byte(prev_message, curr_message)
    assert _canon(prev_message)[diff.first_diff_byte:diff.first_diff_byte + 1] == b"e"


def test_compare_request_prefix_system_hoist() -> None:
    prev_system = "You are a concise assistant."
    curr_system = prev_system + "\n\nNew rule: ZETA-9"
    prev = {"system": prev_system, "messages": [{"role": "user", "content": "ALPHA"}]}
    curr = {"system": curr_system, "messages": [{"role": "user", "content": "ALPHA"}, {"role": "user", "content": "hello"}]}
    diff = probe.compare_request_prefix(prev, curr)
    assert diff.stable is False
    assert diff.first_diff_section == "system"
    assert diff.first_diff_byte == _byte(prev_system, curr_system)


def test_compare_request_prefix_tools() -> None:
    prev_tools = [{"name": "a"}]
    curr_tools = [{"name": "b"}]
    diff = probe.compare_request_prefix({"tools": prev_tools, "messages": []}, {"tools": curr_tools, "messages": []})
    assert diff.stable is False
    assert diff.first_diff_section == "tools"
    assert diff.first_diff_byte == _byte(prev_tools, curr_tools)


def test_compare_request_prefix_ignores_diagnostics_and_max_tokens() -> None:
    messages = [{"role": "user", "content": "x"}]
    prev = {"messages": messages, "diagnostics": {"previous_message_id": "msg_1"}, "max_tokens": 24}
    curr = {"messages": list(messages), "diagnostics": {"previous_message_id": "msg_2"}, "max_tokens": 128}
    diff = probe.compare_request_prefix(prev, curr)
    assert diff.stable is True
    assert diff.first_diff_byte == -1


def test_compare_request_prefix_shrunk() -> None:
    prev = {"messages": [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}]}
    curr = {"messages": [{"role": "user", "content": "a"}]}
    diff = probe.compare_request_prefix(prev, curr)
    assert diff.stable is False
    assert diff.first_diff_section == "messages"
    assert diff.detail == "message list shrunk"


def test_parse_usage_metrics_deepseek() -> None:
    metrics = probe.parse_usage_metrics({
        "prompt_tokens": 10,
        "completion_tokens": 2,
        "prompt_cache_hit_tokens": 8,
        "prompt_cache_miss_tokens": 2,
    })
    assert metrics.cache_read_tokens == 8
    assert metrics.cache_read_field == "prompt_cache_hit_tokens"
    assert metrics.cache_miss_tokens == 2
    assert metrics.prompt_tokens == 10
    assert metrics.completion_tokens == 2


def test_parse_usage_metrics_openai_cached_tokens() -> None:
    metrics = probe.parse_usage_metrics({
        "prompt_tokens": 10,
        "completion_tokens": 3,
        "prompt_tokens_details": {"cached_tokens": 4},
        "completion_tokens_details": {"reasoning_tokens": 1},
    })
    assert metrics.cache_read_tokens == 4
    assert metrics.cache_read_field == "prompt_tokens_details.cached_tokens"
    assert metrics.reasoning_tokens == 1


def test_parse_usage_metrics_prefers_anthropic_when_both_fields_present() -> None:
    from plugin.framework.client.shim_helpers import cache_read_count

    usage = {
        "cache_read_input_tokens": 7,
        "prompt_tokens_details": {"cached_tokens": 3},
        "prompt_cache_hit_tokens": 1,
    }
    metrics = probe.parse_usage_metrics(usage)
    assert metrics.cache_read_tokens == cache_read_count(usage) == 7
    assert metrics.cache_read_field == "cache_read_input_tokens"


def test_parse_usage_metrics_anthropic() -> None:
    metrics = probe.parse_usage_metrics({
        "input_tokens": 11,
        "output_tokens": 5,
        "cache_read_input_tokens": 7,
        "cache_creation_input_tokens": 3,
    })
    assert metrics.prompt_tokens == 11
    assert metrics.completion_tokens == 5
    assert metrics.cache_read_tokens == 7
    assert metrics.cache_read_field == "cache_read_input_tokens"
    assert metrics.cache_creation_tokens == 3


def test_parse_usage_metrics_bool_and_missing() -> None:
    metrics = probe.parse_usage_metrics({
        "cache_read_input_tokens": True,
        "prompt_tokens": True,
        "completion_tokens": False,
        "prompt_tokens_details": {"cached_tokens": True},
    })
    assert metrics.cache_read_tokens is None
    assert metrics.cache_read_field == ""
    assert metrics.prompt_tokens is None
    assert metrics.completion_tokens is None
    empty = probe.parse_usage_metrics(None)
    assert empty.cache_read_tokens is None
    assert empty.prompt_tokens is None
    assert probe.parse_usage_metrics({}).cache_read_field == ""


def test_cli_help(capsys: pytest.CaptureFixture[str]) -> None:
    code = probe.main(["--help"])
    assert code == 0
    text = capsys.readouterr().out
    for flag in ("--endpoint", "--model", "--reasoning-effort", "--list-cases", "--json"):
        assert flag in text


def test_cli_list_cases(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(probe, "load_writeragent_config", _forbid)
    monkeypatch.setattr(probe, "resolve_api_key_for_preset", _forbid)
    monkeypatch.setattr(probe, "fetch_available_models", _forbid)
    monkeypatch.setattr("plugin.framework.client.http_transport.LlmHttpTransport.send", _forbid)
    code = probe.main(["--list-cases"])
    assert code == 0
    text = capsys.readouterr().out
    for spec in probe.CASE_SPECS:
        assert spec.name in text
    for provider in probe.ACCEPTANCE_PROVIDERS:
        assert provider in text


def test_cli_no_keys_text_and_json(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _env_names():
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(probe, "fetch_available_models", _forbid)
    monkeypatch.setattr(probe.keystore, "get_secret", _forbid)
    monkeypatch.setattr("plugin.framework.client.http_transport.LlmHttpTransport.send", _forbid)

    text_code = probe.main(["--no-config"])
    text = capsys.readouterr()
    assert text_code == 0
    assert "missing API key" in text.out
    for provider in probe.ACCEPTANCE_PROVIDERS:
        assert provider in text.out

    json_code = probe.main(["--no-config", "--json"])
    dumped = capsys.readouterr()
    assert json_code == 0
    payload = json.loads(dumped.out)
    assert [row["provider"] for row in payload["providers"]] == list(probe.ACCEPTANCE_PROVIDERS)
    assert "results" not in payload["providers"][0]
    for index, provider in enumerate(probe.ACCEPTANCE_PROVIDERS):
        statuses = {name: cell["status"] for name, cell in payload["matrix"][provider].items()}
        assert set(statuses) == {spec.name for spec in probe.CASE_SPECS}
        assert set(statuses.values()) == {"SKIP"}
        assert "missing API key" in payload["providers"][index]["skipped_reason"]


class _SSE:
    status = 200
    reason = "OK"

    def getheader(self, name: str, default: str | None = None) -> str | None:
        return default

    def read(self, amt: int = -1) -> bytes:
        return b""

    def __iter__(self) -> object:
        payload = {"choices": [{"delta": {"content": "42"}, "finish_reason": "stop"}]}
        yield b"data: " + json.dumps(payload).encode() + b"\n"
        yield b"data: [DONE]\n"


def test_probe_recorder_captures_wire_body_without_auth_values() -> None:
    preset = _preset("deepseek")
    client = probe.make_probe_client(preset, "deepseek-flash", SENTINEL, 30)
    seen: dict[str, str] = {}

    def fake_send(method: str, path: str, body: object, headers: dict[str, str] | None = None, *_args: object, **_kwargs: object) -> _SSE:
        header_map = headers or {}
        seen["authorization"] = header_map.get("Authorization", "")
        seen["x-api-key"] = header_map.get("x-api-key", "")
        return _SSE()

    client._transport.send = fake_send
    recorder = probe.ProbeRecorder()
    recorder.attach(client)
    try:
        outcome = probe.dispatch_case(
            "reasoning_effort_named",
            client,
            recorder,
            preset,
            probe.ProbeArgs(),
            [SENTINEL],
        )
    finally:
        client.close_connection()
    assert seen["authorization"] == f"Bearer {SENTINEL}"
    assert recorder.requests
    captured = recorder.requests[0]
    blob = repr(captured) + captured.body_bytes.decode() + json.dumps(captured.header_names)
    assert SENTINEL not in blob
    assert "Authorization" not in captured.header_names
    assert "x-api-key" not in captured.header_names
    assert "Content-Type" in captured.header_names
    assert isinstance(captured.body_json, dict)
    assert captured.body_json.get("reasoning_effort") == "low"
    assert outcome.status == "PASS"


_PROBE_KEY = "sk-probe-test-key"


class _BytesResponse:
    def __init__(self, status: int, reason: str, body: bytes, lines: list[bytes] | None = None) -> None:
        self.status = status
        self.reason = reason
        self._body = body
        self._lines = lines or []

    def getheader(self, name: str, default: str | None = None) -> str | None:
        return default

    def read(self, amt: int = -1) -> bytes:
        if amt < 0 or amt >= len(self._body):
            data = self._body
            self._body = b""
            return data
        data = self._body[:amt]
        self._body = self._body[amt:]
        return data

    def __iter__(self) -> object:
        yield from self._lines


def _sse_response(events: list[dict[str, object]]) -> _BytesResponse:
    lines = [b"data: " + json.dumps(event).encode() + b"\n" for event in events]
    lines.append(b"data: [DONE]\n")
    return _BytesResponse(200, "OK", b"", lines)


def _openai_sse(text: str) -> _BytesResponse:
    return _sse_response([{"choices": [{"delta": {"content": text}, "finish_reason": "stop"}]}])


def _openai_tool_sse(name: str, call_id: str, arguments: str) -> _BytesResponse:
    return _sse_response([{
        "choices": [{
            "delta": {"tool_calls": [{"index": 0, "id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}]},
            "finish_reason": "tool_calls",
        }],
    }])


def _anthropic_sse(*events: dict[str, object]) -> _BytesResponse:
    return _sse_response([*events, {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}])


def _run_probed_case(preset: probe.EndpointPreset, model: str, case: str, send: object) -> probe.CaseOutcome:
    client = probe.make_probe_client(preset, model, _PROBE_KEY, 30)
    client._transport.send = send  # type: ignore[assignment]
    recorder = probe.ProbeRecorder()
    recorder.attach(client)
    try:
        return probe.dispatch_case(case, client, recorder, preset, probe.ProbeArgs(), [])
    finally:
        client.close_connection()


def _clear_effort_memory(endpoint: str, model: str) -> None:
    from plugin.framework.client import base_provider_shim

    base_provider_shim._EFFORT_UNSUPPORTED.pop((endpoint, model), None)
    stale = [key for key in base_provider_shim._ACCEPTED_EFFORT if key[0] == endpoint and key[1] == model]
    for key in stale:
        base_provider_shim._ACCEPTED_EFFORT.pop(key, None)


def test_named_effort_unsupported_after_parameter_rejected() -> None:
    preset = _preset("anthropic")
    model = "claude-haiku-probe"
    endpoint = normalize_endpoint_url(preset.url)
    _clear_effort_memory(endpoint, model)

    def send(method: str, path: str, body: object, headers: dict[str, str] | None = None, *_args: object, **_kwargs: object) -> _BytesResponse:
        raw = body if isinstance(body, bytes) else str(body or "").encode()
        parsed = json.loads(raw.decode())
        field, _value = probe.effort_field(parsed)
        if field:
            err = b'{"error":{"message":"The model does not support the effort parameter."}}'
            return _BytesResponse(400, "Bad Request", err)
        return _anthropic_sse()

    try:
        first = _run_probed_case(preset, model, "interleaved_thinking", send)
        second = _run_probed_case(preset, model, "reasoning_effort_named", send)
    finally:
        _clear_effort_memory(endpoint, model)
    assert first.status == "UNSUPPORTED"
    assert "does not enable Anthropic thinking" in first.reason
    assert second.status == "UNSUPPORTED"
    assert "already rejected" in second.reason


def test_named_effort_reports_failure_after_effort_learned() -> None:
    preset = _preset("anthropic")
    model = "claude-haiku-probe-fail"
    endpoint = normalize_endpoint_url(preset.url)
    _clear_effort_memory(endpoint, model)

    def send(method: str, path: str, body: object, headers: dict[str, str] | None = None, *_args: object, **_kwargs: object) -> _BytesResponse:
        raw = body if isinstance(body, bytes) else str(body or "").encode()
        parsed = json.loads(raw.decode())
        field, _value = probe.effort_field(parsed)
        if field:
            err = b'{"error":{"message":"The model does not support the effort parameter."}}'
            return _BytesResponse(400, "Bad Request", err)
        return _anthropic_sse()

    try:
        _run_probed_case(preset, model, "interleaved_thinking", send)
        outcome = _run_probed_case(
            preset,
            model,
            "reasoning_effort_named",
            lambda *_a, **_k: _BytesResponse(500, "Internal Server Error", b'{"error":{"message":"boom"}}'),
        )
    finally:
        _clear_effort_memory(endpoint, model)
    assert outcome.status == "FAIL"
    assert outcome.details["http_status"] == 500


def test_interleaved_thinking_names_missing_client_field() -> None:
    anthropic = _run_probed_case(_preset("anthropic"), "claude-probe-nothink", "interleaved_thinking", lambda *_a, **_k: _anthropic_sse())
    assert anthropic.status == "UNSUPPORTED"
    assert "does not enable Anthropic thinking" in anthropic.reason
    google = _run_probed_case(_preset("google"), "gemini-probe", "interleaved_thinking", lambda *_a, **_k: _openai_sse("42"))
    assert google.status == "UNSUPPORTED"
    assert "include_thoughts" in google.reason


def test_mid_conversation_system_fails_when_anthropic_hoists_without_echo() -> None:
    outcome = _run_probed_case(
        _preset("anthropic"),
        "claude-probe-hoist",
        "mid_conversation_system",
        lambda *_a, **_k: _anthropic_sse({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "hello"}}),
    )
    assert outcome.status == "FAIL"
    assert "hoisted" in outcome.reason


def test_numeric_effort_fails_when_client_drops_it() -> None:
    outcome = _run_probed_case(
        _preset("deepseek"),
        "deepseek-flash",
        "reasoning_effort_numeric",
        lambda *_a, **_k: _openai_sse("391"),
    )
    assert outcome.status == "FAIL"
    assert "did not reach the wire" in outcome.reason


def test_interleaved_thinking_fails_when_replay_is_missing() -> None:
    thinking = {
        "type": "content_block_delta",
        "delta": {"type": "thinking_delta", "thinking": "the prefix stays stable"},
    }
    tool_use = {
        "type": "content_block_start",
        "index": 1,
        "content_block": {"type": "tool_use", "id": "toolu_1", "name": "lookup_fact", "input": {}},
    }
    outcome = _run_probed_case(
        _preset("anthropic"),
        "claude-probe-replay",
        "interleaved_thinking",
        lambda *_a, **_k: _anthropic_sse(thinking, tool_use),
    )
    assert outcome.status == "FAIL"
    assert "did not replay" in outcome.reason


def test_interleaved_thinking_fails_without_lookup_fact() -> None:
    stream = _sse_response([
        {"choices": [{"delta": {"reasoning_content": "thinking"}}]},
        {"choices": [{"delta": {"content": "CONTINUED"}, "finish_reason": "stop"}]},
    ])
    outcome = _run_probed_case(
        _preset("deepseek"),
        "deepseek-chat",
        "interleaved_thinking",
        lambda *_a, **_k: stream,
    )
    assert outcome.status == "FAIL"
    assert "did not call lookup_fact" in outcome.reason


def test_max_tokens_truncation_requires_length_finish() -> None:
    turns = iter([_openai_sse("Short."), _openai_sse("RECOVERED")])
    outcome = _run_probed_case(
        _preset("deepseek"),
        "deepseek-chat",
        "max_tokens_truncation",
        lambda *_a, **_k: next(turns),
    )
    assert outcome.status == "FAIL"
    assert "cap was not hit" in outcome.reason


def test_multi_round_tool_loop_requires_status_and_final_answer() -> None:
    turns = iter([
        _openai_tool_sse("get_order_id", "c1", "{\"customer\":\"Ada\"}"),
        _openai_tool_sse("get_order_id", "c2", "{\"customer\":\"Ada\"}"),
        _openai_sse("Your order is ORD-4821."),
    ])
    outcome = _run_probed_case(
        _preset("deepseek"),
        "deepseek-chat",
        "multi_round_tool_loop",
        lambda *_a, **_k: next(turns),
    )
    assert outcome.status == "FAIL"


def test_tool_error_recovery_requires_fallback_figure() -> None:
    turns = iter([
        _openai_tool_sse("read_section", "c1", "{\"section_name\":\"Budget\"}"),
        _openai_sse("The Budget section was not found."),
    ])
    outcome = _run_probed_case(
        _preset("deepseek"),
        "deepseek-chat",
        "tool_error_recovery",
        lambda *_a, **_k: next(turns),
    )
    assert outcome.status == "FAIL"


def test_user_image_input_requires_one_word_red() -> None:
    text = "I cannot see images; primary colors are red, yellow, blue."
    outcome = _run_probed_case(
        _preset("anthropic"),
        "claude-x",
        "user_image_input",
        lambda *_a, **_k: _anthropic_sse({"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}}),
    )
    assert outcome.status == "FAIL"


def _request_json(body: object) -> dict[str, object]:
    raw = body if isinstance(body, bytes) else str(body or "").encode()
    parsed = json.loads(raw.decode())
    assert isinstance(parsed, dict)
    return parsed


def _output_cap(body: dict[str, object]) -> int:
    for key in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
        value = body.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    raise AssertionError("no output cap in " + ", ".join(sorted(str(key) for key in body)))


def _length_empty() -> _BytesResponse:
    return _sse_response([{"choices": [{"delta": {}, "finish_reason": "length"}]}])


def _openai_parallel_tools() -> _BytesResponse:
    return _sse_response([
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "call_temp", "type": "function", "function": {"name": "get_city_temperature", "arguments": "{\"city\":\"Tokyo\"}"}},
        ]}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 1, "id": "call_tz", "type": "function", "function": {"name": "get_city_timezone", "arguments": "{\"city\":\"Tokyo\"}"}},
        ]}, "finish_reason": "tool_calls"}]},
    ])


def _budget_reply(case: str, turn: int) -> _BytesResponse:
    if case == "max_tokens_truncation" and turn == 1:
        return _sse_response([{"choices": [{"delta": {"content": "Prompt caching reuses a stable prefix."}, "finish_reason": "length"}]}])
    if case == "interleaved_thinking" and turn == 1:
        return _sse_response([
            {"choices": [{"delta": {"reasoning_content": "the prefix stays stable"}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_fact", "type": "function", "function": {"name": "lookup_fact", "arguments": "{\"topic\":\"prefix_cache\"}"}}]}, "finish_reason": "tool_calls"}]},
        ])
    if case == "parallel_tool_calls" and turn == 1:
        return _openai_parallel_tools()
    if case == "parallel_tool_calls":
        return _openai_sse("Tokyo is 18C, timezone Asia/Tokyo.")
    return _openai_sse("RECOVERED")


def test_probe_turns_use_the_output_budget() -> None:
    """Every case cap is at least 1024, except truncation turn 1 (24) and its recovery turn (4096)."""
    preset = _preset("deepseek")
    model = "probe-budget"
    endpoint = normalize_endpoint_url(preset.url)
    _clear_effort_memory(endpoint, model)
    try:
        for spec in probe.CASE_SPECS:
            caps: list[int] = []

            def send(method: str, path: str, body: object, headers: dict[str, str] | None = None, *_args: object, _caps: list[int] = caps, _name: str = spec.name, **_kwargs: object) -> _BytesResponse:
                parsed = _request_json(body)
                _caps.append(_output_cap(parsed))
                return _budget_reply(_name, len(_caps))

            _run_probed_case(preset, model, spec.name, send)
            assert caps, spec.name
            if spec.name == "max_tokens_truncation":
                assert caps == [24, probe.PROBE_RECOVERY_MAX_TOKENS]
            else:
                assert all(cap >= probe.PROBE_MAX_TOKENS for cap in caps), (spec.name, caps)
            if spec.name in ("interleaved_thinking", "mid_conversation_system", "parallel_tool_calls", "prefix_stability"):
                assert len(caps) >= 2, (spec.name, caps)
    finally:
        _clear_effort_memory(endpoint, model)


def test_only_parallel_tool_calls_forces_the_wire_flag() -> None:
    """The parallel case rewrites the flag to true. Every other case leaves the shim's false or omits it."""
    preset = _preset("deepseek")
    model = "probe-parallel-flag"
    endpoint = normalize_endpoint_url(preset.url)
    _clear_effort_memory(endpoint, model)
    try:
        for spec in probe.CASE_SPECS:
            flags: list[object] = []

            def send(method: str, path: str, body: object, headers: dict[str, str] | None = None, *_args: object, _flags: list[object] = flags, _name: str = spec.name, **_kwargs: object) -> _BytesResponse:
                parsed = _request_json(body)
                _flags.append(parsed.get("parallel_tool_calls", "absent"))
                return _budget_reply(_name, len(_flags))

            _run_probed_case(preset, model, spec.name, send)
            assert flags, spec.name
            if spec.name == "parallel_tool_calls":
                assert all(flag is True for flag in flags), flags
            else:
                assert all(flag is False or flag == "absent" for flag in flags), (spec.name, flags)
    finally:
        _clear_effort_memory(endpoint, model)


def test_parallel_tool_calls_accepts_both_results() -> None:
    bodies: list[dict[str, object]] = []

    def send(method: str, path: str, body: object, headers: dict[str, str] | None = None, *_args: object, **_kwargs: object) -> _BytesResponse:
        bodies.append(_request_json(body))
        if len(bodies) == 1:
            return _openai_parallel_tools()
        return _openai_sse("Tokyo is 18C, timezone Asia/Tokyo.")

    outcome = _run_probed_case(_preset("deepseek"), "deepseek-chat", "parallel_tool_calls", send)
    assert outcome.status == "PASS"
    assert outcome.reason == "both tool results were accepted (flag forced; shipped client sends false)"
    assert outcome.details["forced_parallel_tool_calls"] is True
    assert [body.get("parallel_tool_calls") for body in bodies] == [True, True]
    assert all(_output_cap(body) >= probe.PROBE_MAX_TOKENS for body in bodies)


def test_parallel_tool_calls_names_the_single_call() -> None:
    seen: list[dict[str, object]] = []

    def send(method: str, path: str, body: object, headers: dict[str, str] | None = None, *_args: object, **_kwargs: object) -> _BytesResponse:
        seen.append(_request_json(body))
        return _openai_tool_sse("get_city_temperature", "call_1", "{\"city\":\"Tokyo\"}")

    outcome = _run_probed_case(_preset("deepseek"), "deepseek-chat", "parallel_tool_calls", send)
    assert outcome.status == "FAIL"
    assert seen[0]["parallel_tool_calls"] is True
    assert "1 tool call" in outcome.reason
    assert "get_city_temperature" in outcome.reason
    assert "(flag forced; shipped client sends false)" in outcome.reason
    assert outcome.details["forced_parallel_tool_calls"] is True


def test_parallel_tool_calls_leaves_anthropic_body_without_the_flag() -> None:
    seen: list[dict[str, object]] = []

    def send(method: str, path: str, body: object, headers: dict[str, str] | None = None, *_args: object, **_kwargs: object) -> _BytesResponse:
        seen.append(_request_json(body))
        return _anthropic_sse({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "one call"}})

    outcome = _run_probed_case(_preset("anthropic"), "claude-probe-parallel", "parallel_tool_calls", send)
    assert outcome.status == "FAIL"
    assert "parallel_tool_calls" not in seen[0]
    assert "none" in outcome.reason
    assert "(flag forced; shipped client sends false)" in outcome.reason
    assert outcome.details["forced_parallel_tool_calls"] is True


def test_parallel_tool_calls_forces_responses_flag() -> None:
    """Pins the outbound flag only. The SSE reply is not a Responses stream."""
    preset = probe.EndpointPreset(
        label="OpenAI",
        url="https://api.openai.com/v1",
        provider="openai",
        normalized_url=normalize_endpoint_url("https://api.openai.com/v1"),
        requires_key=True,
        env_vars=(),
    )
    seen: list[dict[str, object]] = []

    def send(method: str, path: str, body: object, headers: dict[str, str] | None = None, *_args: object, **_kwargs: object) -> _BytesResponse:
        seen.append(_request_json(body))
        return _openai_sse("ignored")

    _run_probed_case(preset, "gpt-6", "parallel_tool_calls", send)
    assert seen
    assert seen[0]["parallel_tool_calls"] is True
    assert _output_cap(seen[0]) >= probe.PROBE_MAX_TOKENS


def test_mid_conversation_system_unsupported_when_hoisted_rule_is_obeyed() -> None:
    outcome = _run_probed_case(
        _preset("anthropic"),
        "claude-probe-hoist-obey",
        "mid_conversation_system",
        lambda *_a, **_k: _anthropic_sse({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "hello there ZETA-9"}}),
    )
    assert outcome.status == "UNSUPPORTED"
    assert "hoisted" in outcome.reason
    assert "echoed ZETA-9" in outcome.reason


@pytest.mark.parametrize("case", [
    "interleaved_thinking",
    "mid_conversation_system",
    "user_image_input",
    "parallel_tool_calls",
    "multi_round_tool_loop",
    "tool_error_recovery",
    "max_tokens_truncation",
])
def test_empty_length_turn_reports_output_budget(case: str) -> None:
    """An empty length finish is the shared budget FAIL, including the early checks."""
    preset = _preset("deepseek")
    model = f"probe-empty-{case}"
    endpoint = normalize_endpoint_url(preset.url)
    _clear_effort_memory(endpoint, model)
    bodies: list[dict[str, object]] = []

    def send(method: str, path: str, body: object, headers: dict[str, str] | None = None, *_args: object, **_kwargs: object) -> _BytesResponse:
        bodies.append(_request_json(body))
        return _length_empty()

    try:
        outcome = _run_probed_case(preset, model, case, send)
    finally:
        _clear_effort_memory(endpoint, model)
    assert outcome.status == "FAIL"
    assert outcome.reason == probe._OUTPUT_BUDGET_REASON
    assert outcome.details == {"finish_reason": "length"}
    if case == "max_tokens_truncation":
        # Each empty length turn with unset effort retries once at low effort.
        assert [_output_cap(b) for b in bodies] == [24, 24, probe.PROBE_RECOVERY_MAX_TOKENS, probe.PROBE_RECOVERY_MAX_TOKENS]
        assert bodies[1]["reasoning_effort"] == "low"
        assert bodies[3]["reasoning_effort"] == "low"


def test_parallel_rewrite_keeps_shim_json_encoding() -> None:
    """Non-ASCII stays escaped the way ``BaseProviderShim._post`` encodes the body."""
    payload = {"messages": [{"content": "東京"}], "parallel_tool_calls": False}
    raw = json.dumps(payload).encode("utf-8")
    rewritten = probe._with_parallel_tool_calls(raw)
    payload["parallel_tool_calls"] = True
    assert rewritten == json.dumps(payload).encode("utf-8")
    assert "東京".encode() not in rewritten
    untouched = json.dumps({"messages": [{"content": "東京"}]}).encode("utf-8")
    assert probe._with_parallel_tool_calls(untouched) is untouched


def test_prompt_requires_one_endpoint(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("plugin.framework.client.http_transport.LlmHttpTransport.send", _forbid)
    code = probe.main(["--prompt", "hi", "--endpoint", "deepseek,anthropic", "--no-config"])
    assert code == 2
    assert "got 2" in capsys.readouterr().err


def test_report_matrix_keeps_both_endpoints() -> None:
    def report(endpoint: str, status: probe.Status) -> probe.ProviderReport:
        return probe.ProviderReport(
            "deepseek",
            "DeepSeek",
            endpoint,
            "deepseek-chat",
            "env:DEEPSEEK_API_KEY",
            "",
            [probe.CaseOutcome("c", status, "", {})],
        )

    payload = probe.build_report_payload([
        report("https://api.deepseek.com", "PASS"),
        report("https://api.deepseek.com/beta", "FAIL"),
    ])
    matrix = payload["matrix"]
    assert set(matrix) == {"deepseek", "https://api.deepseek.com/beta"}
    assert matrix["https://api.deepseek.com/beta"]["c"]["status"] == "FAIL"
    assert matrix["deepseek"]["c"]["status"] == "PASS"


def test_excerpt_redacts_before_truncating() -> None:
    secret = "sk-ABCDEFGHIJKLMNOPQRSTUVWX"
    out = probe.excerpt("x" * 150 + " " + secret, [secret])
    assert "sk-ABCDEF" not in out


def test_analyze_resume_reports_stringified_list_and_length(capsys: pytest.CaptureFixture[str]) -> None:
    stringified = {"function": {"name": "apply_markdown", "arguments": json.dumps({"markdown": "['# Hi']"})}}
    probe._print_tool_calls([stringified], [])
    listed = {"function": {"name": "apply_markdown", "arguments": json.dumps({"markdown": ["# A", "# B"]})}}
    probe._print_tool_calls([listed], [])
    via_ast = {"function": {"name": "apply_markdown", "arguments": "{'markdown': ['# A']}"}}
    probe._print_tool_calls([via_ast], [])
    text = capsys.readouterr().out
    assert "WARNING: Content looks like a stringified list!" in text
    assert "content is list of 2 items." in text
    assert "content is list of 1 items." in text
    assert "ast.literal_eval succeeded" in text
