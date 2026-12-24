import pytest

from plugin.framework.client.provider_detection import (
    canonical_model_id,
    get_provider_from_endpoint,
    is_local_host,
)

def test_get_provider_from_endpoint():
    assert get_provider_from_endpoint("https://api.together.xyz/v1") == "together"
    assert get_provider_from_endpoint("https://api.together.ai/v1") == "together"


def test_huggingface_router_host_only():
    assert get_provider_from_endpoint("https://router.huggingface.co/v1") == "huggingface"
    assert get_provider_from_endpoint("https://sub.router.huggingface.co/v1") == "huggingface"
    assert get_provider_from_endpoint("https://huggingface.co/v1") is None
    assert get_provider_from_endpoint("https://notrouter.huggingface.co/v1") is None
    assert get_provider_from_endpoint("https://router.huggingface.co.example/v1") is None

def test_is_local_host():
    assert is_local_host("localhost") is True
    assert is_local_host("127.0.0.1") is True
    assert is_local_host("192.168.1.5") is True
    assert is_local_host("100.64.0.1") is False
    assert is_local_host("100.127.255.254") is False
    assert is_local_host("8.8.8.8") is False


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("localhost.", True),
        ("127.0.0.1.", True),
        ("example.com.", False),
        ("sub.localhost", True),
        ("sub.localhost.", True),
        ("localhost.localdomain", True),
        ("sub.localhost.localdomain", True),
        ("notlocalhost", False),
        ("localhost.example.com", False),
        ("127.1", True),
        ("2130706433", True),
        ("0x7f000001", True),
        ("0177.0.0.1", True),
        ("10.1", True),
        ("169.254.43518", True),
        ("0xa9fea9fe", True),
        ("134744072", False),
        ("0x08080808", False),
        ("1681915905", False),
        ("1.1.1.1", False),
        ("example.com", False),
        ("api.openai.com", False),
        ("127.example.com", False),
        ("127.0.0.1\x00x", False),
    ],
)
def test_is_local_host_legacy_ipv4_and_public(host: str, expected: bool):
    assert is_local_host(host) is expected


@pytest.mark.parametrize(
    ("endpoint", "secrets"),
    [
        (
            "https://user:Hunter2pw@h.example:1a34/s/AbCdEfGhIjKlMnOpQr/v1",
            ("hunter2pw", "abcdefghijklmnopqr"),
        ),
        ("https://user:Hunter2pw@[::1/v1", ("hunter2pw",)),
        ("https://user:Hunter2pw@ho\u2100st/x", ("hunter2pw",)),
    ],
)
def test_invalid_endpoint_details_hide_secrets(endpoint, secrets):
    import traceback
    from plugin.framework.errors import ConfigError

    with pytest.raises(ConfigError) as exc_info:
        get_provider_from_endpoint(endpoint)
    assert exc_info.value.code == "CONFIG_INVALID_URL"
    shown = exc_info.value.details["endpoint"].lower()
    tb = "".join(traceback.format_exception(exc_info.value)).lower()
    for secret in secrets:
        assert secret not in shown
        assert secret not in tb


@pytest.mark.parametrize(
    ("model_id", "endpoint", "expected"),
    [
        ("models/gemini-3.1-pro", "https://generativelanguage.googleapis.com", "gemini-3.1-pro"),
        ("models/gemini-3.1-pro", "https://generativelanguage.googleapis.com/v1beta/openai", "gemini-3.1-pro"),
        ("gemini-3.1-pro", "https://generativelanguage.googleapis.com/v1beta/openai", "gemini-3.1-pro"),
        ("models/gemini-4-helium", "http://localhost:8080", "models/gemini-4-helium"),
        ("models/gemini-4-helium", "https://openrouter.ai/api", "models/gemini-4-helium"),
        ("models/gemini-4-helium", "", "models/gemini-4-helium"),
        ("models/gemini-4-helium", "http://localhost:1a34", "models/gemini-4-helium"),
        ("models/gemini-4-helium", "http://[::1", "models/gemini-4-helium"),
    ],
)
def test_canonical_model_id(model_id, endpoint, expected):
    assert canonical_model_id(model_id, endpoint) == expected
