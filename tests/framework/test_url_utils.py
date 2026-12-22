import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from plugin.framework.constants import EXTENSION_ID_LIBREPY, EXTENSION_ID_WRITERAGENT
from plugin.framework.url_utils import (
    dispatch_command_from_url,
    get_api_version_suffix,
    get_url_domain,
    get_url_hostname,
    get_url_path,
    get_url_path_and_query,
    get_url_query_dict,
    host_matches,
    is_http_url,
    is_pdf_url,
    matches_extension_dispatch_url,
    normalize_endpoint_url,
    normalize_file_url,
    path_to_file_url,
)
from tests.harness.crosshair import assert_crosshair_clean

class TestNormalizeEndpointUrl():

    def test_strips_trailing_v1(self):
        assert normalize_endpoint_url('https://api.example.com/v1') == 'https://api.example.com'
        assert normalize_endpoint_url('https://api.example.com/v1/') == 'https://api.example.com'
        assert normalize_endpoint_url('https://openrouter.ai/api/v1') == 'https://openrouter.ai/api'

    def test_google_normalization(self):
        assert normalize_endpoint_url("https://generativelanguage.googleapis.com/v1beta/openai") == "https://generativelanguage.googleapis.com"
        assert normalize_endpoint_url("https://generativelanguage.googleapis.com/v1beta") == "https://generativelanguage.googleapis.com"
        assert normalize_endpoint_url("https://generativelanguage.googleapis.com/v1") == "https://generativelanguage.googleapis.com"
        assert normalize_endpoint_url("https://generativelanguage.googleapis.com") == "https://generativelanguage.googleapis.com"

    def test_google_chat_url_roundtrip(self):
        stored = normalize_endpoint_url("https://generativelanguage.googleapis.com/v1beta/openai")
        suffix = get_api_version_suffix(stored)
        assert stored + suffix + "/chat/completions" == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
        assert stored + suffix + "/models" == "https://generativelanguage.googleapis.com/v1beta/openai/models"

    def test_empty_and_whitespace(self):
        assert normalize_endpoint_url('') == ''
        assert normalize_endpoint_url('  ') == ''

    def test_lowercases_scheme_and_host(self):
        assert (
            normalize_endpoint_url("Https://Generativelanguage.Googleapis.com/v1beta")
            == "https://generativelanguage.googleapis.com"
        )
        assert normalize_endpoint_url("HTTP://Localhost:11434/v1") == "http://localhost:11434"
        assert normalize_endpoint_url("Https://Example.COM/CustomPath/v1") == "https://example.com/CustomPath"

    def test_zai_normalization(self):
        # Legacy bare-host /v4 strips to host-only storage
        assert normalize_endpoint_url("https://api.z.ai/v4") == "https://api.z.ai"
        assert normalize_endpoint_url("https://z.ai/v4") == "https://z.ai"
        # General OpenAI-compatible base
        assert normalize_endpoint_url("https://api.z.ai/api/paas/v4") == "https://api.z.ai/api/paas"
        # Z.ai coding-plan endpoint
        assert normalize_endpoint_url("https://api.z.ai/api/coding/paas/v4") == "https://api.z.ai/api/coding/paas"
        # /v1 fallback strip for Z.ai
        assert normalize_endpoint_url("https://api.z.ai/v1") == "https://api.z.ai"

    def test_zai_chat_url_roundtrip(self):
        stored = normalize_endpoint_url("https://api.z.ai/api/paas/v4")
        suffix = get_api_version_suffix(stored)
        assert stored + suffix + "/chat/completions" == "https://api.z.ai/api/paas/v4/chat/completions"

    def test_zai_match_uses_hostname_not_path(self):
        # Non-empty path: /v4, not the bare-host /api/paas/v4.
        assert get_api_version_suffix("https://api.z.ai/v1") == "/v4"
        assert get_api_version_suffix("https://z.ai/api") == "/v4"
        # Path text and a lookalike label are not z.ai.
        assert get_api_version_suffix("https://evil.example/z.ai") == "/v1"
        assert get_api_version_suffix("https://notz.ai/") == "/v1"

    def test_openwebui_normalization(self):
        # /api is stripped when is_openwebui is True (re-appended as get_api_version_suffix)
        assert normalize_endpoint_url("http://localhost:3000/api", is_openwebui=True) == "http://localhost:3000"
        # /api is NOT stripped when is_openwebui is False (OpenRouter-style bases keep /api)
        assert normalize_endpoint_url("http://localhost:3000/api", is_openwebui=False) == "http://localhost:3000/api"
        # Pasted /api/v1 must become host-only in one pass (avoid stored .../api → .../api/api/...)
        assert normalize_endpoint_url("http://localhost:3000/api/v1", is_openwebui=True) == "http://localhost:3000"
        assert normalize_endpoint_url("http://localhost:3000/api/v1/", is_openwebui=True) == "http://localhost:3000"
        assert normalize_endpoint_url("http://localhost:3000/v1", is_openwebui=True) == "http://localhost:3000"

    def test_openwebui_normalize_idempotent(self):
        for raw in (
            "http://localhost:3000",
            "http://localhost:3000/api",
            "http://localhost:3000/api/v1",
            "http://localhost:3000/v1",
            "http://localhost:3000/api/",
        ):
            once = normalize_endpoint_url(raw, is_openwebui=True)
            twice = normalize_endpoint_url(once, is_openwebui=True)
            assert twice == once
            # Round-trip to chat URL uses /api once
            assert once + get_api_version_suffix(once, is_openwebui=True) + "/chat/completions" == "http://localhost:3000/api/chat/completions"

class TestApiVersionSuffix():

    def test_google_suffix(self):
        assert get_api_version_suffix("https://generativelanguage.googleapis.com") == "/v1beta/openai"

    def test_zai_suffix(self):
        assert get_api_version_suffix("https://api.z.ai") == "/api/paas/v4"
        assert get_api_version_suffix("https://z.ai") == "/api/paas/v4"
        assert get_api_version_suffix("https://api.z.ai/api/paas") == "/v4"
        assert get_api_version_suffix("https://api.z.ai/api/coding/paas") == "/v4"
        assert get_api_version_suffix("https://other-api.com") == "/v1"

    def test_openwebui_suffix(self):
        assert get_api_version_suffix("http://localhost:3000", is_openwebui=True) == "/api"
        assert get_api_version_suffix("http://localhost:3000", is_openwebui=False) == "/v1"

class TestGetUrlQueryDict:
    def test_normal_query(self):
        url = "https://example.com?a=1&b=2"
        assert get_url_query_dict(url) == {'a': ['1'], 'b': ['2']}

    def test_multiple_values(self):
        url = "https://example.com?a=1&a=2"
        assert get_url_query_dict(url) == {'a': ['1', '2']}

    def test_no_query(self):
        url = "https://example.com"
        assert get_url_query_dict(url) == {}

    def test_encoded_characters(self):
        url = "https://example.com?q=hello%20world"
        assert get_url_query_dict(url) == {'q': ['hello world']}

    def test_empty_input(self):
        assert get_url_query_dict("") == {}


class TestLibrePyDispatchUrl:
    class _Url:
        def __init__(self, complete="", path="", protocol=""):
            self.Complete = complete
            self.Path = path
            self.Protocol = protocol

    def test_command_from_path(self):
        url = self._Url(path="main.settings")
        assert dispatch_command_from_url(url) == "main.settings"

    def test_command_from_complete_when_path_empty(self):
        url = self._Url(complete="org.extension.librepy:scripting.run_python_dialog", path="")
        assert dispatch_command_from_url(url) == "scripting.run_python_dialog"

    def test_matches_protocol_and_complete(self):
        assert matches_extension_dispatch_url(
            self._Url(protocol="org.extension.librepy:", path="main.settings"),
            EXTENSION_ID_LIBREPY,
        )
        assert matches_extension_dispatch_url(
            self._Url(complete="org.extension.librepy:main.settings"),
            EXTENSION_ID_LIBREPY,
        )
        assert not matches_extension_dispatch_url(
            self._Url(protocol="org.extension.writeragent:", path="main.settings"),
            EXTENSION_ID_LIBREPY,
        )
        assert matches_extension_dispatch_url(
            self._Url(protocol="org.extension.writeragent:", path="main.settings"),
            EXTENSION_ID_WRITERAGENT,
        )
        assert matches_extension_dispatch_url(
            self._Url(complete="org.extension.writeragent:main.settings"),
            EXTENSION_ID_WRITERAGENT,
        )
        assert not matches_extension_dispatch_url(
            self._Url(protocol="org.extension.librepy:", path="main.settings"),
            EXTENSION_ID_WRITERAGENT,
        )
        assert not matches_extension_dispatch_url(
            self._Url(protocol="org.extension.librepy2:", path="main.settings"),
            EXTENSION_ID_LIBREPY,
        )
        assert not matches_extension_dispatch_url(
            self._Url(protocol="org.extension.writeragent2:", path="main.settings"),
            EXTENSION_ID_WRITERAGENT,
        )

    def test_command_from_complete_writeragent_prefix(self):
        url = self._Url(complete="org.extension.writeragent:main.settings", path="")
        assert dispatch_command_from_url(url) == "main.settings"


class TestPathToFileUrl:
    def test_posix_absolute_uses_three_slashes(self):
        url = path_to_file_url("/home/user/Writing/Test.odt")
        assert url == "file:///home/user/Writing/Test.odt"

    def test_posix_absolute_normalizes_dot_segments(self):
        url = path_to_file_url("/home/user/../Writing/Test.odt")
        assert url == "file:///home/Writing/Test.odt"


class TestHostMatches:
    def test_exact_match(self):
        assert host_matches("z.ai", "z.ai") is True
        assert host_matches("openrouter.ai", "openrouter.ai") is True

    def test_subdomain_match(self):
        assert host_matches("api.z.ai", "z.ai") is True
        assert host_matches("sub.api.z.ai", "z.ai") is True
        assert host_matches("notz.ai", "z.ai") is False

    def test_multiple_domains(self):
        assert host_matches("together.xyz", "together.ai", "together.xyz") is True
        assert host_matches("api.together.ai", "together.ai", "together.xyz") is True
        assert host_matches("other.com", "together.ai", "together.xyz") is False

    def test_case_insensitive(self):
        assert host_matches("API.Z.AI", "z.ai") is True


class TestUrlAccessors:
    def test_get_url_hostname(self):
        assert get_url_hostname("https://example.com:8080/foo") == "example.com"
        assert get_url_hostname("https://[::1]:8080/foo") == "::1"
        assert get_url_hostname("https://[::1") == ""
        assert get_url_hostname("https://example.com:abc/foo") == "example.com"
        assert get_url_hostname("https://example.com:99999/foo") == "example.com"
        assert get_url_hostname("not a url") == ""
        assert get_url_hostname(None) == ""

    def test_get_url_domain(self):
        assert get_url_domain("https://api.example.com/v1") == "example.com"
        assert get_url_domain("http://localhost/x") == "localhost"
        assert get_url_domain("https://[::1]/") == "::1"
        assert get_url_domain("") == ""
        assert get_url_domain(None) == ""
        # Last two labels. IPv4 stays "3.4" so the visit status line does not change.
        assert get_url_domain("https://1.2.3.4/x") == "3.4"

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://WWW.BBC.CO.UK/a", "bbc.co.uk"),
            ("https://bbc.co.uk/", "bbc.co.uk"),
            ("https://user:p@news.abc.net.au:8443/", "abc.net.au"),
            ("https://www.soumu.go.jp/", "soumu.go.jp"),
            # The suffix itself, and a two-letter host with no dot.
            ("https://co.uk/", "co.uk"),
            ("http://uk/", "uk"),
            # A two-letter TLD without a generic second level, and a listed label under a long TLD.
            ("https://api.t.co/x", "t.co"),
            ("https://www.spiegel.de/", "spiegel.de"),
            ("https://a.b.com.example.org/", "example.org"),
            ("https://www.co.com/", "co.com"),
        ],
    )
    def test_get_url_domain_country_second_level(self, url, expected):
        assert get_url_domain(url) == expected

    def test_get_url_path(self):
        assert get_url_path("https://example.com/foo/bar?q=1") == "/foo/bar"
        assert get_url_path("https://example.com") == ""
        assert get_url_path(None) == ""

    def test_get_url_path_and_query(self):
        assert get_url_path_and_query("https://example.com/foo?q=1") == "/foo?q=1"
        assert get_url_path_and_query("https://example.com") == "/"
        assert get_url_path_and_query(None) == "/"

    def test_is_http_url(self):
        assert is_http_url("http://example.com/a.png") is True
        assert is_http_url("https://example.com/a.png") is True
        assert is_http_url("HTTP://example.com/a.png") is True
        assert is_http_url("HTTPS://example.com/a.png") is True
        assert is_http_url("HtTpS://example.com/a.png") is True
        assert is_http_url("http") is False
        assert is_http_url("http:example.com") is False
        assert is_http_url("httpx://example.com/a.png") is False
        assert is_http_url("ftp://example.com/a.png") is False
        assert is_http_url("file:///tmp/a.png") is False
        assert is_http_url("data:image/png;base64,abc") is False
        assert is_http_url('data:image/svg+xml,<svg xmlns="http://www.w3.org/2000/svg"/>') is False
        assert is_http_url("/rel.png") is False
        assert is_http_url("") is False
        assert is_http_url(None) is False
        assert is_http_url(5) is False

    def test_is_pdf_url(self):
        assert is_pdf_url("https://example.com/doc.pdf") is True
        assert is_pdf_url("https://example.com/doc.PDF") is True
        assert is_pdf_url("https://example.com/doc.pdf?dl=1") is True
        assert is_pdf_url("https://example.com/doc.txt") is False
        assert is_pdf_url(None) is False


class TestNormalizeFileUrl:
    def test_repairs_legacy_urljoin_form(self):
        assert normalize_file_url("file:/home/user/Writing/Test.odt") == "file:///home/user/Writing/Test.odt"
        assert normalize_file_url("file:///home/user/Writing/Test.odt") == "file:///home/user/Writing/Test.odt"
        assert normalize_file_url("  file:/tmp/a.odt  ") == "file:///tmp/a.odt"
        assert normalize_file_url("private:factory/swriter") == "private:factory/swriter"
        assert normalize_file_url("") == ""


CROSSHAIR_MODULE = "plugin/framework/url_utils.py"

_urls = st.one_of(
    st.just(""),
    st.just("   "),
    st.just(None),
    st.from_regex(r"https://[a-z0-9.-]{1,20}\.com(/[a-z0-9]{0,8}){0,3}", fullmatch=True),
    st.sampled_from(
        [
            "https://api.example.com/v1",
            "https://api.example.com/v1/",
            "https://openrouter.ai/api/v1",
            "https://api.z.ai/v4",
            "https://api.z.ai/api/paas/v4",
            "http://localhost:3000/api",
            "http://localhost:3000/api/v1",
            "http://localhost:3000/v1",
            "http://localhost:3000",
        ]
    ),
)

# OpenWebUI paste shapes: bare host plus common mistaken suffixes.
_owu_urls = st.sampled_from(
    [
        "http://localhost:3000",
        "http://localhost:3000/",
        "http://localhost:3000/api",
        "http://localhost:3000/api/",
        "http://localhost:3000/api/v1",
        "http://localhost:3000/api/v1/",
        "http://localhost:3000/v1",
        "http://127.0.0.1:8080/api/v1",
        "https://owu.example.com/api",
    ]
)


@pytest.mark.verification
def test_url_helpers_long_and_odd_do_not_precontract() -> None:
    from plugin.framework.deal_shim import DEAL_MAX_URL

    too_long = "https://example.com/" + ("a" * DEAL_MAX_URL)
    assert normalize_endpoint_url(too_long).startswith("https://example.com/")
    assert get_url_hostname(too_long) == "example.com"
    assert is_pdf_url(too_long) is False
    assert normalize_endpoint_url(None) == ""  # type: ignore[arg-type]
    assert normalize_endpoint_url(1) == ""  # type: ignore[arg-type]


@pytest.mark.verification
@given(url=_urls)
@settings(max_examples=80)
def test_hypothesis_normalize_idempotent(url) -> None:
    once = normalize_endpoint_url(url, is_openwebui=False)
    twice = normalize_endpoint_url(once, is_openwebui=False)
    assert twice == once
    assert isinstance(once, str)
    if not url or not isinstance(url, str) or not str(url).strip():
        assert once == ""


@pytest.mark.verification
@given(url=_owu_urls)
@settings(max_examples=40)
def test_hypothesis_openwebui_normalize_idempotent(url: str) -> None:
    once = normalize_endpoint_url(url, is_openwebui=True)
    twice = normalize_endpoint_url(once, is_openwebui=True)
    assert twice == once
    assert not once.lower().endswith(("/api", "/api/v1", "/v1"))


@pytest.mark.verification
@given(
    url=st.one_of(
        st.just(""),
        st.text(alphabet=st.characters(blacklist_categories=("Cs",), max_codepoint=127), max_size=40),
        st.sampled_from(["https://api.z.ai", "http://x"]),
    )
)
@settings(max_examples=50)
def test_hypothesis_api_suffix_shape(url: str) -> None:
    suffix = get_api_version_suffix(url)
    assert suffix in {"/v1", "/v4", "/api/paas/v4", "/v1beta/openai"}


def test_path_from_file_url_scheme_case_and_unc(monkeypatch: pytest.MonkeyPatch) -> None:
    from plugin.framework.url_utils import path_from_file_url

    # Check the POSIX rules first, even on Windows; the nt rules (UNC paths) are below.
    monkeypatch.setattr("plugin.framework.url_utils.os.name", "posix")
    assert path_from_file_url("FILE:///tmp/x") == "/tmp/x"
    assert path_from_file_url("File:/tmp/x") == "/tmp/x"
    assert path_from_file_url("file://localhost/tmp/x") == "/tmp/x"
    assert path_from_file_url("file://server/share/a") == "/share/a"
    assert path_from_file_url("file:tmp") is None
    assert path_from_file_url("FILE:") is None

    monkeypatch.setattr("plugin.framework.url_utils.os.name", "nt")
    assert path_from_file_url("file:///C:/x") == r"C:\x"
    assert path_from_file_url("FILE:///C:/x") == r"C:\x"
    assert path_from_file_url("file://localhost/C:/x") == r"C:\x"
    assert path_from_file_url("file://LocalHost/C:/Users/a") == r"C:\Users\a"
    assert path_from_file_url("file://server/share/a") == r"\\server\share\a"
    assert path_from_file_url("file://server/C:/x") == r"\\server\C:\x"


# CrossHair marked slow (excluded from default make test).
@pytest.mark.verification
@pytest.mark.slow
def test_crosshair_url_utils_if_available() -> None:
    assert_crosshair_clean(CROSSHAIR_MODULE, timeout=600)
