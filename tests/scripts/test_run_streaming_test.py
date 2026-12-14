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
    assert len(got) == len(ENDPOINT_PRESETS) == 14
    for preset, (label, url) in zip(got, ENDPOINT_PRESETS):
        assert preset.label == label
        assert preset.url == url
        assert preset.provider == get_provider_from_endpoint(url)


def test_resolve_endpoints_unknown() -> None:
    with pytest.raises(ValueError, match="unknown endpoint"):
        probe.resolve_endpoints(["https://example.com/v1"])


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
        assert reason == "provider API documents named effort levels only"
    names = [spec.name for spec, _reason in probe.select_case_plan(_preset("deepseek"), "deepseek-flash")]
    assert len(names) == 10
    assert names.index("interleaved_thinking") < names.index("reasoning_effort_named")
    assert names.index("reasoning_effort_named") < names.index("reasoning_effort_numeric")


def test_select_case_plan_prefix_local() -> None:
    for provider in ("ollama", "lmstudio"):
        reason = _reasons(provider, None)["prefix_stability"]
        assert reason == "local server does not report provider cache-hit stats"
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
    assert len(probe.CASE_SPECS) == 10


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
        assert provider in text.out or provider.title() in text.out or _preset(provider).label in text.out

    json_code = probe.main(["--no-config", "--json"])
    dumped = capsys.readouterr()
    assert json_code == 0
    payload = json.loads(dumped.out)
    assert [row["provider"] for row in payload["providers"]] == list(probe.ACCEPTANCE_PROVIDERS)
    for provider in probe.ACCEPTANCE_PROVIDERS:
        statuses = {name: cell["status"] for name, cell in payload["matrix"][provider].items()}
        assert set(statuses) == {spec.name for spec in probe.CASE_SPECS}
        assert set(statuses.values()) == {"SKIP"}
        assert "missing API key" in payload["providers"][0]["skipped_reason"] or any(
            "missing API key" in row["skipped_reason"] for row in payload["providers"]
        )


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
