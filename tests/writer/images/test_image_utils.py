import pytest
import sys
from plugin.framework.constants import get_plugin_dir

import glob
import os
import json
import base64
import tempfile
from unittest.mock import MagicMock, patch

# Add parent directory to path to import core
sys.path.insert(0, os.path.dirname(get_plugin_dir()))

from plugin.writer.images.image_utils import ImageService, EndpointImageProvider, IMAGE_DOWNLOAD_MAX_BYTES
from plugin.framework.client.base_provider_shim import canonical_aspect_ratio, canonical_resolution
from plugin.framework.client.http_transport import HttpResult
from plugin.framework.client.llm_client import LlmClient
from plugin.framework.errors import NetworkError
from plugin.tests.testing_utils import cancelled_scope, create_mock_client, MockContext

class TestEndpointImageProvider:
    def setup_method(self):
        self.mock_ctx = MockContext()
        self.api_config = {"model": "test-model"}
        with patch('plugin.writer.images.image_utils.LlmClient'):
            self.provider = EndpointImageProvider(self.api_config, self.mock_ctx)
            self.mock_client = self.provider.client

    @patch('plugin.writer.images.image_utils.sync_request')
    def test_generate_openrouter_url(self, mock_sync):
        self.mock_client.config.get.side_effect = lambda k, d=None: True if k == "is_openrouter" else d
        self.mock_client.make_chat_request.return_value = ("POST", "/chat", "{}", {})

        mock_resp = {
            "content": "Here is your image",
            "images": [{"image_url": {"url": "http://example.com/image.png"}}]
        }
        self.mock_client.request_with_tools.return_value = mock_resp
        mock_sync.return_value = HttpResult(200, b"\x89PNG\r\n\x1a\nfake-image-data", "image/png")

        paths, err = self.provider.generate("test prompt")

        assert len(paths) == 1
        assert err == ""
        assert paths[0].endswith(".png")
        from plugin.framework.config import get_config
        mock_sync.assert_called_once_with(
            "http://example.com/image.png",
            parse_json=False,
            include_meta=True,
            timeout=get_config("request_timeout"),
            max_bytes=IMAGE_DOWNLOAD_MAX_BYTES,
            cancel=None,
            status_callback=None,
            shared=False,
        )
        os.unlink(paths[0])

    def test_generate_openrouter_b64(self):
        self.mock_client.config.get.side_effect = lambda k, d=None: True if k == "is_openrouter" else d
        self.mock_client.make_chat_request.return_value = ("POST", "/chat", "{}", {})

        # Mock OpenRouter response with b64 image
        b64_data = base64.b64encode(b"\x89PNG\r\n\x1a\nfake-image-data-b64").decode()
        mock_resp = {
            "images": [{"image_url": f"data:image/png;base64,{b64_data}"}]
        }
        self.mock_client.request_with_tools.return_value = mock_resp

        paths, err = self.provider.generate("test prompt")

        assert len(paths) == 1
        assert err == ""
        assert paths[0].endswith(".png")
        with open(paths[0], 'rb') as f:
            assert f.read() == b"\x89PNG\r\n\x1a\nfake-image-data-b64"
        os.unlink(paths[0])

    def test_generate_standard_b64(self):
        self.mock_client.config.get.return_value = False # Not OpenRouter
        b64_data = base64.b64encode(b"\x89PNG\r\n\x1a\nstandard-b64-data").decode()
        self.mock_client.image_completion.return_value = [b64_data]

        paths, err = self.provider.generate("test prompt")

        assert len(paths) == 1
        assert err == ""
        assert paths[0].endswith(".png")
        with open(paths[0], 'rb') as f:
            assert f.read() == b"\x89PNG\r\n\x1a\nstandard-b64-data"
        os.unlink(paths[0])

    @patch('plugin.writer.images.image_utils.sync_request')
    def test_fallback_logic_url(self, mock_sync):
        self.mock_client.config.get.side_effect = lambda k, d=None: True if k == "is_openrouter" else d
        self.mock_client.make_chat_request.return_value = ("POST", "/chat", "{}", {})

        mock_resp = {
            "content": "http://fallback.com/image.png",
            "images": []
        }
        self.mock_client.request_with_tools.return_value = mock_resp
        mock_sync.return_value = HttpResult(200, b"\x89PNG\r\n\x1a\nfallback-image-data", "image/png")

        paths, err = self.provider.generate("test prompt")

        assert len(paths) == 1
        assert err == ""
        assert paths[0].endswith(".png")
        from plugin.framework.config import get_config
        mock_sync.assert_called_with(
            "http://fallback.com/image.png",
            parse_json=False,
            include_meta=True,
            timeout=get_config("request_timeout"),
            max_bytes=IMAGE_DOWNLOAD_MAX_BYTES,
            cancel=None,
            status_callback=None,
            shared=False,
        )
        os.unlink(paths[0])

    def test_fallback_logic_b64(self):
        self.mock_client.config.get.side_effect = lambda k, d=None: True if k == "is_openrouter" else d
        self.mock_client.make_chat_request.return_value = ("POST", "/chat", "{}", {})

        # Mock response where image is in content (fallback b64)
        b64_data = base64.b64encode(b"\x89PNG\r\n\x1a\nfallback-b64-data").decode()
        mock_resp = {
            "content": f"Check this out: data:image/png;base64,{b64_data}",
            "images": []
        }
        self.mock_client.request_with_tools.return_value = mock_resp

        paths, err = self.provider.generate("test prompt")

        assert len(paths) == 1
        assert err == ""
        with open(paths[0], 'rb') as f:
            assert f.read() == b"\x89PNG\r\n\x1a\nfallback-b64-data"
        os.unlink(paths[0])

    def test_scoping_bug_fix_verification(self):
        """
        Verifies that the scoping bug is fixed.
        """
        self.mock_client.config.get.return_value = False # Standard path
        self.mock_client.image_completion.return_value = [] # No images

        # This should NOT crash now. It should just return [].
        result = self.provider.generate("test prompt")
        assert result == ([], "No image data returned from provider")

    def test_generate_error_handling_missing_fields(self):
        """When provider response lacks expected image fields, ensure we return ([], '')."""
        self.mock_client.config.get.side_effect = lambda k, d=None: True if k == "is_openrouter" else d
        self.mock_client.make_chat_request.return_value = ("POST", "/chat", "{}", {})

        # Missing image_url key
        mock_resp = {
            "images": [{"wrong_key": "http://example.com/image.png"}]
        }
        self.mock_client.request_with_tools.return_value = mock_resp

        paths, err = self.provider.generate("test prompt")
        assert paths == []
        assert err == "No image data returned from provider"

    def test_fallback_logic_non_string_content(self):
        """When provider response content is non-string (e.g. dict or list), fallback should handle it gracefully."""
        self.mock_client.config.get.side_effect = lambda k, d=None: True if k == "is_openrouter" else d
        self.mock_client.make_chat_request.return_value = ("POST", "/chat", "{}", {})

        # Content is a list or dict instead of str
        mock_resp = {
            "content": [{"type": "text", "text": "no image here"}],
            "images": []
        }
        self.mock_client.request_with_tools.return_value = mock_resp

        paths, err = self.provider.generate("test prompt")
        assert paths == []
        assert err == "No image data returned from provider"

    def test_generate_multi_image(self):
        """If provider returns multiple images, ensure paths preserves ordering and all paths are created/cleaned."""
        self.mock_client.config.get.return_value = False # Not OpenRouter

        b64_data1 = base64.b64encode(b"\x89PNG\r\n\x1a\nmulti-image-b64-data-1").decode()
        b64_data2 = base64.b64encode(b"\x89PNG\r\n\x1a\nmulti-image-b64-data-2").decode()
        self.mock_client.image_completion.return_value = [b64_data1, b64_data2]

        paths, err = self.provider.generate("test prompt")

        assert len(paths) == 2
        assert err == ""

        assert paths[0].endswith(".png")
        with open(paths[0], 'rb') as f:
            assert f.read() == b"\x89PNG\r\n\x1a\nmulti-image-b64-data-1"

        assert paths[1].endswith(".png")
        with open(paths[1], 'rb') as f:
            assert f.read() == b"\x89PNG\r\n\x1a\nmulti-image-b64-data-2"

        os.unlink(paths[0])
        os.unlink(paths[1])

    def test_fallback_logic_invalid_data_url(self):
        """For OpenRouter fallback content path, verify behavior when content contains a partial/invalid data URL string."""
        self.mock_client.config.get.side_effect = lambda k, d=None: True if k == "is_openrouter" else d
        self.mock_client.make_chat_request.return_value = ("POST", "/chat", "{}", {})

        # Invalid data URL
        mock_resp = {
            "content": "Check this out: data:image/png;invalid",
            "images": []
        }
        self.mock_client.request_with_tools.return_value = mock_resp

        paths, err = self.provider.generate("test prompt")

        assert paths == []
        assert err == "No image data returned from provider"

    @patch('plugin.writer.images.image_utils.LlmClient')
    def test_edit_image_openrouter_sends_multimodal_message(self, mock_client_cls):
        """When OpenRouter and source_image are set, make_chat_request receives message content with text + image_url."""
        mock_client = create_mock_client()
        mock_client.config.get.side_effect = lambda k, d=None: True if k == "is_openrouter" else d
        mock_client_cls.return_value = mock_client
        mock_client.make_chat_request.return_value = ("POST", "/chat", "{}", {})
        mock_client.request_with_tools.return_value = {"images": []}
        provider = EndpointImageProvider({"model": "test"}, MockContext())
        provider.client = mock_client

        b64 = "abc123"
        provider.generate("edit prompt", source_image=b64)

        mock_client.make_chat_request.assert_called_once()
        call_messages = mock_client.make_chat_request.call_args[0][0]
        assert len(call_messages) == 1
        content = call_messages[0]["content"]
        assert isinstance(content, list)
        assert content[0] == {"type": "text", "text": "edit prompt"}
        assert content[1]["type"] == "image_url"
        assert content[1]["image_url"]["url"] == "data:image/png;base64," + b64

    @patch('plugin.writer.images.image_utils.LlmClient')
    def test_edit_image_standard_endpoint_passes_source_image(self, mock_client_cls):
        """When not OpenRouter and source_image is set, image_completion is called with source_image."""
        mock_client = create_mock_client()
        mock_client.image_completion.return_value = [base64.b64encode(b"edited").decode()]
        mock_client_cls.return_value = mock_client
        provider = EndpointImageProvider({"model": "test"}, MockContext())
        provider.client = mock_client

        b64 = "xyz789"
        provider.generate("edit prompt", source_image=b64)

        mock_client.image_completion.assert_called_once()
        kwargs = mock_client.image_completion.call_args[1]
        assert kwargs.get("source_image") == b64

    @patch('plugin.writer.images.image_utils.LlmClient')
    def test_image_generation_raises_user_stopped_on_stop(self, mock_client_cls):
        """User cancel during image generation must raise ToolExecutionError with USER_STOPPED."""
        from plugin.framework.errors import NetworkError, ToolExecutionError

        mock_client = create_mock_client()
        mock_client.image_completion.side_effect = NetworkError("aborted", code="STOPPED")
        mock_client_cls.return_value = mock_client
        provider = EndpointImageProvider({"model": "test"}, MockContext())
        provider.client = mock_client

        with pytest.raises(ToolExecutionError) as exc_info:
            provider.generate("test prompt", cancel=cancelled_scope())
        assert exc_info.value.code == "USER_STOPPED"

        # Modalities path: NetworkError(code="STOPPED") from request_with_tools
        mock_client_openrouter = create_mock_client()
        mock_client_openrouter.config.get.side_effect = lambda k, d=None: True if k == "is_openrouter" else d
        mock_client_openrouter.make_chat_request.return_value = ("POST", "/chat", "{}", {})
        mock_client_openrouter.request_with_tools.side_effect = NetworkError("aborted", code="STOPPED")
        provider_or = EndpointImageProvider({"model": "test"}, MockContext())
        provider_or.client = mock_client_openrouter

        with pytest.raises(ToolExecutionError) as exc_info:
            provider_or.generate("test prompt", cancel=cancelled_scope())
        assert exc_info.value.code == "USER_STOPPED"

        # Fallback http content path: NetworkError(code="STOPPED") from _save_url
        mock_client_fallback = create_mock_client()
        mock_client_fallback.config.get.side_effect = lambda k, d=None: True if k == "is_openrouter" else d
        mock_client_fallback.make_chat_request.return_value = ("POST", "/chat", "{}", {})
        mock_client_fallback.request_with_tools.return_value = {
            "content": "http://fallback.com/image.png",
            "images": [],
        }
        provider_fb = EndpointImageProvider({"model": "test"}, MockContext())
        provider_fb.client = mock_client_fallback

        with patch("plugin.writer.images.image_utils.sync_request", side_effect=NetworkError("aborted", code="STOPPED")):
            with pytest.raises(ToolExecutionError) as exc_info:
                provider_fb.generate("test prompt", cancel=cancelled_scope())
            assert exc_info.value.code == "USER_STOPPED"

    def test_save_url_content_type_and_magic_validation(self, tmp_path, monkeypatch):
        """_save_url rejects HTML and non-image bytes, and validates image magic."""
        import glob
        import tempfile

        # Tip: own temp dir, so other workers' wa-img-* files never show up in the diff.
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

        provider = EndpointImageProvider({"model": "test"}, MockContext())

        # HTML body with content_type="text/html" raises and leaves no wa-img-* file
        html_result = HttpResult(200, b"<html><body>Not an image</body></html>", "text/html")
        before_files = set(glob.glob(os.path.join(tempfile.gettempdir(), "wa-img-*")))
        with patch("plugin.writer.images.image_utils.sync_request", return_value=html_result):
            with pytest.raises(RuntimeError, match="Invalid Content-Type"):
                provider._save_url("https://example.com/not-image.html")
        after_files = set(glob.glob(os.path.join(tempfile.gettempdir(), "wa-img-*")))
        assert after_files == before_files

        # image/png plus PNG magic returns a .png path
        png_data = b"\x89PNG\r\n\x1a\n" + b"\x00" * 20
        png_result = HttpResult(200, png_data, "image/png")
        with patch("plugin.writer.images.image_utils.sync_request", return_value=png_result):
            path = provider._save_url("https://example.com/real.png")
            assert path.endswith(".png")
            assert os.path.isfile(path)
            with open(path, "rb") as f:
                assert f.read() == png_data
            os.unlink(path)

        # image/png plus b"not-an-image" raises
        bad_result = HttpResult(200, b"not-an-image", "image/png")
        before_files = set(glob.glob(os.path.join(tempfile.gettempdir(), "wa-img-*")))
        with patch("plugin.writer.images.image_utils.sync_request", return_value=bad_result):
            with pytest.raises(RuntimeError, match="not a recognized image format"):
                provider._save_url("https://example.com/bad.png")
        after_files = set(glob.glob(os.path.join(tempfile.gettempdir(), "wa-img-*")))
        assert after_files == before_files

    def test_generic_provider_refuses_image_edit_and_sends_no_request(self):
        """Generic OpenAI-compatible providers refuse edits instead of sending image_url."""
        config = {"endpoint": "https://api.example.com", "model": "test-model"}
        client = LlmClient(config, MockContext())
        with patch.object(client, "_request_json") as mock_request:
            with pytest.raises(ValueError, match="cannot edit"):
                client.image_completion("a cat", None, 1024, 1024, source_image="b64data")
            with pytest.raises(ValueError, match="cannot edit"):
                client.image_completion("a cat", None, 1024, 1024, image_url="https://example.com/a.png")
        mock_request.assert_not_called()

    def test_openrouter_image_request_uses_input_references_for_edit(self):
        """OpenRouter /images img2img must send input_references, not top-level image_url.

        OpenRouter ignores image_url on POST /api/v1/images (HTTP 200, no input image
        tokens), so a selected graphic would not be edited.
        """
        config = {"endpoint": "https://openrouter.ai/api", "model": "black-forest-labs/flux.2-klein-4b", "is_openrouter": True}
        client = LlmClient(config, MockContext())
        with patch.object(client, "resolve_auth", return_value={"provider": "openrouter"}):
            method, path, body, headers = client._get_shim().build_image_request("make him a wizard", None, 1024, 1024, source_image="b64data")
        data = json.loads(body.decode("utf-8"))
        assert "image_url" not in data
        assert data["input_references"] == [{"type": "image_url", "image_url": {"url": "data:image/png;base64,b64data"}}]

    def test_openai_image_request_uses_images_edits_for_edit(self):
        """Official OpenAI img2img is POST /images/edits JSON images[].image_url, not generations image_url."""
        config = {"endpoint": "https://api.openai.com", "model": "gpt-image-2", "api_key": "sk-test"}
        client = LlmClient(config, MockContext())
        with patch.object(client, "resolve_auth", return_value={"provider": "openai"}):
            method, path, body, headers = client._get_shim().build_image_request("a cat", "gpt-image-2", 1024, 1024)
            data = json.loads(body.decode("utf-8"))
            assert path.endswith("/images/generations")
            assert not (path.endswith("/images/edits"))
            assert "image_url" not in data
            assert "images" not in data
            assert "steps" not in data
            assert "response_format" not in data

            method, path, body, headers = client._get_shim().build_image_request(
                "make him a wizard", "gpt-image-2", 1024, 1024, source_image="b64data"
            )
        data = json.loads(body.decode("utf-8"))
        assert path.endswith("/images/edits")
        assert "image_url" not in data
        assert data["images"] == [{"image_url": "data:image/png;base64,b64data"}]
        assert "response_format" not in data
        assert data["model"] == "gpt-image-2"

    @pytest.mark.parametrize("model", ["dall-e-3", "dall-e-2"])
    def test_openai_dalle_rejects_edit(self, model):
        """dall-e-3 cannot edit; dall-e-2 edits were multipart and this client sends JSON."""
        config = {"endpoint": "https://api.openai.com", "model": model, "api_key": "sk-test"}
        client = LlmClient(config, MockContext())
        with patch.object(client, "resolve_auth", return_value={"provider": "openai"}):
            with pytest.raises(ValueError) as raised:
                client._get_shim().build_image_request("make it dusk", model, 1024, 1024, source_image="b64data")
        msg = str(raised.value).lower()
        assert model in msg
        assert "cannot edit" in msg
        assert "or dall-e-2" not in msg

    def test_together_image_request_uses_reference_images_for_edit(self):
        """Together default image models (Flash Image / FLUX.2) want reference_images, not image_url."""
        config = {"endpoint": "https://api.together.xyz", "model": "google/flash-image-2.5"}
        client = LlmClient(config, MockContext())
        with patch.object(client, "resolve_auth", return_value={"provider": "together"}):
            method, path, body, headers = client._get_shim().build_image_request("a cat", "google/flash-image-2.5", 1024, 1024)
            data = json.loads(body.decode("utf-8"))
            assert "image_url" not in data
            assert "reference_images" not in data
            assert "size" not in data
            assert data["width"] == 1024
            assert data["height"] == 1024

            method, path, body, headers = client._get_shim().build_image_request(
                "wide", "google/flash-image-2.5", 896, 512
            )
            data = json.loads(body.decode("utf-8"))
            assert data["width"] == 896
            assert data["height"] == 512
            assert "size" not in data

            method, path, body, headers = client._get_shim().build_image_request(
                "make him a wizard", "google/flash-image-2.5", 1024, 1024, source_image="b64data"
            )
        data = json.loads(body.decode("utf-8"))
        assert "image_url" not in data
        assert data["reference_images"] == ["data:image/png;base64,b64data"]

    def test_together_kontext_image_request_uses_image_url_for_edit(self):
        """FLUX.1 Kontext on Together documents a single image_url string."""
        config = {"endpoint": "https://api.together.xyz", "model": "black-forest-labs/FLUX.1-kontext-pro"}
        client = LlmClient(config, MockContext())
        with patch.object(client, "resolve_auth", return_value={"provider": "together"}):
            method, path, body, headers = client._get_shim().build_image_request(
                "a lake", "black-forest-labs/FLUX.1-kontext-pro", 896, 512
            )
            create = json.loads(body.decode("utf-8"))
            assert create["aspect_ratio"] == "16:9"
            assert "size" not in create
            assert "width" not in create
            assert "height" not in create

            method, path, body, headers = client._get_shim().build_image_request(
                "watercolor", "black-forest-labs/FLUX.1-kontext-pro", 1024, 1024, source_image="b64data"
            )
        data = json.loads(body.decode("utf-8"))
        assert data["image_url"] == "data:image/png;base64,b64data"
        assert "reference_images" not in data
        assert "size" not in data
        assert "width" not in data
        assert "height" not in data
        assert data["aspect_ratio"] == "1:1"

    def test_failure_returns_non_empty_message(self):
        from plugin.framework.errors import NetworkError

        self.mock_client.config.get.return_value = False  # not OpenRouter
        self.mock_client.image_completion.side_effect = NetworkError("provider rejected the request")
        paths, err = self.provider.generate("test prompt")
        assert paths == []
        assert err == "provider rejected the request"

    def test_partial_multi_image_failure_cleans_up(self, tmp_path, monkeypatch):
        import glob
        import tempfile

        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
        self.mock_client.config.get.return_value = False  # not OpenRouter
        good = base64.b64encode(b"\x89PNG\r\n\x1a\ngood-image").decode()
        bad = base64.b64encode(b"not-an-image").decode()
        self.mock_client.image_completion.return_value = [good, bad]
        paths, err = self.provider.generate("test prompt")
        assert paths == []
        assert "not a recognized image format" in err
        assert glob.glob(os.path.join(tempfile.gettempdir(), "wa-img-*")) == []

    @patch("plugin.writer.images.image_utils.sync_request")
    def test_generate_standard_url_downloads(self, mock_sync):
        self.mock_client.config.get.return_value = False
        png_bytes = b"\x89PNG\r\n\x1a\nurl-bytes"
        self.mock_client.image_completion.return_value = ["https://cdn.example/img.png"]
        mock_sync.return_value = HttpResult(200, png_bytes, "image/png")

        paths, err = self.provider.generate("test prompt")

        assert len(paths) == 1
        assert err == ""
        assert paths[0].endswith(".png")
        try:
            with open(paths[0], "rb") as f:
                assert f.read() == png_bytes
        finally:
            os.unlink(paths[0])
        assert mock_sync.call_count == 1
        assert mock_sync.call_args.args == ("https://cdn.example/img.png",)
        assert mock_sync.call_args.kwargs["max_bytes"] == IMAGE_DOWNLOAD_MAX_BYTES

    @patch("plugin.writer.images.image_utils.sync_request")
    def test_openrouter_image_ref_uppercase_http_and_non_url_http_prefix(self, mock_sync):
        self.mock_client.config.get.side_effect = lambda k, d=None: True if k == "is_openrouter" else d
        self.mock_client.make_chat_request.return_value = ("POST", "/chat", "{}", {})
        png_bytes = b"\x89PNG\r\n\x1a\nupper-http-image"
        mock_sync.return_value = HttpResult(200, png_bytes, "image/png")

        self.mock_client.request_with_tools.return_value = {
            "content": "",
            "images": [{"image_url": {"url": "HTTPS://example.com/upper.png"}}],
        }
        paths, err = self.provider.generate("test prompt")
        assert len(paths) == 1
        assert err == ""
        try:
            assert mock_sync.call_args.args == ("HTTPS://example.com/upper.png",)
        finally:
            os.unlink(paths[0])

        mock_sync.reset_mock()
        for non_url in ("http error occurred", "httpx://example.com/bad.png"):
            self.mock_client.request_with_tools.return_value = {
                "content": non_url,
                "images": [],
            }
            paths, err = self.provider.generate("test prompt")
            assert paths == []
            assert err == "No image data returned from provider"
        mock_sync.assert_not_called()

    @patch("plugin.writer.images.image_utils.sync_request")
    def test_generate_url_non_http_scheme_refused(self, mock_sync):
        self.mock_client.config.get.return_value = False
        for bad_url in (
            "file:///etc/passwd",
            "ftp://example.com/x.png",
            'data:image/svg+xml,<svg xmlns="http://www.w3.org/2000/svg"/>',
        ):
            self.mock_client.image_completion.return_value = [bad_url]
            paths, err = self.provider.generate("test prompt")
            assert paths == []
            assert "Unsupported URL scheme" in err
        mock_sync.assert_not_called()

    @patch("plugin.writer.images.image_utils.sync_request")
    def test_generate_standard_uppercase_url_downloads(self, mock_sync):
        self.mock_client.config.get.return_value = False
        png_bytes = b"\x89PNG\r\n\x1a\nupper-url-bytes"
        self.mock_client.image_completion.return_value = ["HTTP://cdn.example/img.png"]
        mock_sync.return_value = HttpResult(200, png_bytes, "image/png")

        paths, err = self.provider.generate("test prompt")

        assert len(paths) == 1
        assert err == ""
        try:
            assert mock_sync.call_args.args == ("HTTP://cdn.example/img.png",)
        finally:
            os.unlink(paths[0])

    @patch("plugin.writer.images.image_utils.sync_request")
    def test_generate_url_oversized_fails_cleanly(self, mock_sync, tmp_path, monkeypatch):
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
        self.mock_client.config.get.return_value = False
        self.mock_client.image_completion.return_value = ["https://cdn.example/huge.png"]
        mock_sync.side_effect = NetworkError("HTTP response exceeded 33554432 bytes", code="HTTP_ERROR")

        paths, err = self.provider.generate("test prompt")

        assert paths == []
        assert "exceeded" in err
        assert glob.glob(os.path.join(tempfile.gettempdir(), "wa-img-*")) == []

class TestImageService:
    def test_endpoint_provider_with_none_config(self):
        """ImageService(..., None) must not call .get on None (regression: generate_image / endpoint)."""
        mock_ctx = MagicMock()
        api = {
            "endpoint": "https://api.example/v1",
            "api_key": "k",
            "is_openrouter": False,
        }
        with (
            patch("plugin.writer.images.image_utils.get_api_config", return_value=api.copy()),
            patch("plugin.writer.images.image_utils.get_image_model", return_value="image-model-fallback"),
            patch.object(EndpointImageProvider, "generate", autospec=True, return_value=([], "")) as mock_gen,
        ):
            service = ImageService(mock_ctx)
            service.generate_image("test prompt")
            provider = mock_gen.call_args[0][0]
            assert isinstance(provider, EndpointImageProvider)
            assert provider.model == "image-model-fallback"

    def test_default_model_comes_from_provider_defaults(self):
        with patch("plugin.writer.images.image_utils.get_image_model", return_value="provider-default-image"):
            provider = EndpointImageProvider({"endpoint": "https://api.example/v1", "api_key": "k"}, MagicMock())
        assert provider.model == "provider-default-image"

    def test_generate_image_fills_none_dimensions(self, monkeypatch):
        import plugin.writer.images.image_utils as image_utils_mod

        sizes = {"image_base_size": 1024, "image_steps": 20}
        monkeypatch.setattr(image_utils_mod, "get_config", lambda key: sizes.get(key, 0))
        fake_provider = MagicMock()
        fake_provider.generate.return_value = (["/tmp/x.png"], "")
        service = ImageService(MagicMock())
        with patch("plugin.writer.images.image_utils.EndpointImageProvider", return_value=fake_provider):
            paths, err = service.generate_image("a cat", width=None, height=None)

        assert (paths, err) == (["/tmp/x.png"], "")
        kwargs = fake_provider.generate.call_args.kwargs
        assert kwargs["width"] == 1024
        assert kwargs["height"] == 1024
        assert kwargs["steps"] == 20

    def test_openrouter_image_request_uses_resolved_model(self):
        """Per-request image_model must reach make_chat_request (OpenRouter modalities path)."""
        mock_ctx = MagicMock()
        api = {
            "endpoint": "https://openrouter.ai/api/v1",
            "api_key": "k",
            "is_openrouter": True,
            "model": "default-init-model",
        }
        provider = EndpointImageProvider(api, mock_ctx)
        captured: dict[str, object] = {}

        def fake_make_chat_request(messages, max_tokens=512, tools=None, stream=False, model=None, **kw):
            captured["model"] = model
            return "POST", "/v1/chat/completions", '{"model":"wrong","messages":[]}', {}

        def fake_request_with_tools(messages, body_override=None, model=None, **kw):
            captured["rwt_model"] = model
            return {"content": "", "images": []}

        with (
            patch.object(provider.client, "make_chat_request", side_effect=fake_make_chat_request),
            patch.object(provider.client, "request_with_tools", side_effect=fake_request_with_tools),
        ):
            provider.generate("a dog", width=512, height=512, image_model="multimodal-custom-model")

        assert captured.get("model") == "multimodal-custom-model"
        assert captured.get("rwt_model") == "multimodal-custom-model"

    def test_openrouter_image_request_dedicated_routing(self):
        """Image models should route to image_completion on OpenRouter."""
        mock_ctx = MagicMock()
        api = {
            "endpoint": "https://openrouter.ai/api/v1",
            "api_key": "k",
            "is_openrouter": True,
            "model": "default-init-model",
        }
        provider = EndpointImageProvider(api, mock_ctx)
        captured = {}

        def fake_image_completion(prompt, model=None, width=512, height=512, steps=None, source_image=None, **kwargs):
            captured["prompt"] = prompt
            captured["model"] = model
            captured["width"] = width
            captured["height"] = height
            return [base64.b64encode(b"fake").decode()]

        with (
            patch("plugin.writer.images.image_utils.is_image_only_model", return_value=True),
            patch.object(provider.client, "image_completion", side_effect=fake_image_completion)
        ):
            provider.generate("a dog", width=1024, height=1024, image_model="black-forest-labs/flux.2-klein-4b")

        assert captured.get("prompt") == "a dog"
        assert captured.get("model") == "black-forest-labs/flux.2-klein-4b"
        assert captured.get("width") == 1024
        assert captured.get("height") == 1024

    def test_openrouter_chat_path_sends_image_config_aspect(self):
        """Gemini multimodal create must hint aspect_ratio / 0.5K via image_config."""
        mock_ctx = MagicMock()
        api = {
            "endpoint": "https://openrouter.ai/api/v1",
            "api_key": "k",
            "is_openrouter": True,
            "model": "google/gemini-3.1-flash-lite-image",
        }
        provider = EndpointImageProvider(api, mock_ctx)
        captured: dict[str, object] = {}

        def fake_make_chat_request(messages, max_tokens=512, tools=None, stream=False, model=None, **kw):
            return "POST", "/v1/chat/completions", '{"model":"m","messages":[]}', {}

        def fake_request_with_tools(messages, body_override=None, model=None, **kw):
            captured["body"] = json.loads(body_override)
            return {"content": "", "images": []}

        with (
            patch("plugin.writer.images.image_utils.is_image_only_model", return_value=False),
            patch.object(provider.client, "make_chat_request", side_effect=fake_make_chat_request),
            patch.object(provider.client, "request_with_tools", side_effect=fake_request_with_tools),
        ):
            provider.generate(
                "a tabby cat",
                width=512,
                height=512,
                aspect_ratio="square",
                image_model="google/gemini-3.1-flash-lite-image",
            )

        body = captured["body"]
        assert isinstance(body, dict)
        assert body["modalities"] == ["image"]
        assert body["image_config"] == {"aspect_ratio": "1:1", "image_size": "0.5K"}
        assert "size" not in body

    def test_openrouter_chat_edit_omits_image_config(self):
        """Img2img must not send sidebar size/aspect; source image defines geometry."""
        mock_ctx = MagicMock()
        api = {
            "endpoint": "https://openrouter.ai/api/v1",
            "api_key": "k",
            "is_openrouter": True,
            "model": "google/gemini-3.1-flash-lite-image",
        }
        provider = EndpointImageProvider(api, mock_ctx)
        captured: dict[str, object] = {}

        def fake_make_chat_request(messages, max_tokens=512, tools=None, stream=False, model=None, **kw):
            return "POST", "/v1/chat/completions", '{"model":"m","messages":[]}', {}

        def fake_request_with_tools(messages, body_override=None, model=None, **kw):
            captured["body"] = json.loads(body_override)
            return {"content": "", "images": []}

        tiny_png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        with (
            patch("plugin.writer.images.image_utils.is_image_only_model", return_value=False),
            patch.object(provider.client, "make_chat_request", side_effect=fake_make_chat_request),
            patch.object(provider.client, "request_with_tools", side_effect=fake_request_with_tools),
        ):
            provider.generate(
                "make it fancier",
                width=512,
                height=512,
                aspect_ratio="square",
                source_image=tiny_png_b64,
                image_model="google/gemini-3.1-flash-lite-image",
            )

        body = captured["body"]
        assert isinstance(body, dict)
        assert body["modalities"] == ["image"]
        assert "image_config" not in body


class TestCanonicalAspectRatio:
    def test_canonical_aspect_ratio_named_and_pixels(self):
        assert canonical_aspect_ratio(named="square") == "1:1"
        assert canonical_aspect_ratio(named="Square") == "1:1"
        assert canonical_aspect_ratio(named="Landscape (16:9)") == "16:9"
        assert canonical_aspect_ratio(named="landscape_3_2") == "3:2"
        assert canonical_aspect_ratio(1024, 1024) == "1:1"
        assert canonical_aspect_ratio(1024, 576) == "16:9"
        assert canonical_aspect_ratio(896, 512) == "16:9"
        # 1:2 is within an absolute 0.12 of 9:16, but 2:1 is not within 0.12
        # of 16:9. Both stay unmapped so the caller sends the pixel size.
        assert canonical_aspect_ratio(512, 1024) is None
        assert canonical_aspect_ratio(1024, 512) is None
        assert canonical_aspect_ratio(1024, 768) == "4:3"
        assert canonical_aspect_ratio(768, 1024) == "3:4"

    def test_canonical_resolution_tiers_and_clamps(self):
        assert canonical_resolution(512, 512) == "512"
        assert canonical_resolution(1024, 1024) == "1K"
        assert canonical_resolution(2048, 2048) == "2K"
        assert canonical_resolution(4096, 4096) == "4K"
        assert canonical_resolution(512, 512, family="openrouter_chat") == "0.5K"
        assert canonical_resolution(1024, 1024, family="openrouter_chat") == "1K"
        assert canonical_resolution(2048, 2048, family="openrouter_chat") == "2K"
        assert canonical_resolution(4096, 4096, family="openrouter_chat") == "4K"
        assert canonical_resolution(512, 512, family="grok") == "1k"
        assert canonical_resolution(1024, 1024, family="grok") == "1k"
        assert canonical_resolution(2048, 2048, family="grok") == "2k"
        assert canonical_resolution(4096, 4096, family="grok") == "2k"
        assert canonical_resolution(512, 512, family="imagen") == "1K"
        assert canonical_resolution(1024, 768, family="imagen") == "1K"
        assert canonical_resolution(2048, 2048, family="imagen") == "2K"
        assert canonical_resolution(4096, 4096, family="imagen") == "2K"
        assert canonical_resolution(0, 512) is None




def test_resolve_generation_size_enums():
    from plugin.writer.images.images import resolve_generation_size

    w43, h43, ratio43 = resolve_generation_size(1024, "4:3")
    w32, h32, ratio32 = resolve_generation_size(1024, "3:2")
    assert (w43, h43) != (w32, h32)
    assert (w43, h43) == (1344, 1024)
    assert ratio43 == "4:3"
    assert (w32, h32) == (1536, 1024)
    assert ratio32 == "3:2"

    w34, h34, ratio34 = resolve_generation_size(1024, "3:4")
    w23, h23, ratio23 = resolve_generation_size(1024, "2:3")
    assert (w34, h34) != (w23, h23)
    assert (w34, h34) == (1024, 1344)
    assert ratio34 == "3:4"
    assert (w23, h23) == (1024, 1536)
    assert ratio23 == "2:3"

    for enum_val in ["square", "landscape_16_9", "portrait_9_16", "landscape_3_2", "portrait_2_3", "1:1", "4:3", "3:4", "16:9", "9:16"]:
        w, h, wire = resolve_generation_size(1024, enum_val)
        assert w % 64 == 0
        assert h % 64 == 0
        assert wire is not None


def test_resolve_generation_size_omitted_and_explicit():
    from plugin.writer.images.images import resolve_generation_size

    w, h, wire = resolve_generation_size(1024, "Landscape (3:2)")
    assert (w, h, wire) == (1536, 1024, "3:2")

    w, h, wire = resolve_generation_size(1024, "Square")
    assert (w, h, wire) == (1024, 1024, "1:1")

    w, h, wire = resolve_generation_size(1024, "16:9", width=1280, height=720)
    assert (w, h, wire) == (1280, 720, "16:9")

    w, h, wire = resolve_generation_size(1024, "16:9", width=1000, height=200)
    assert (w, h, wire) == (1000, 200, None)

    # Single-sided dimension scales the omitted side from canonical aspect without 64-multiple flooring
    assert resolve_generation_size(1024, "square", width=512) == (512, 512, "1:1")
    assert resolve_generation_size(1024, "square", height=512) == (512, 512, "1:1")
    assert resolve_generation_size(1024, "16:9", width=512) == (512, 288, "16:9")
    assert resolve_generation_size(1024, "16:9", height=288) == (512, 288, "16:9")

    # Small base_size values floor at 64 px rather than 0 px
    assert resolve_generation_size(10, "square") == (64, 64, "1:1")
    assert resolve_generation_size(40, "16:9") == (64, 64, "1:1")
    assert resolve_generation_size(64, "16:9") == (64, 64, "1:1")


def test_resolve_edit_generation_size_uses_base_size_and_closest_aspect():
    from plugin.writer.images.images import resolve_edit_generation_size

    # 16:9 long edge stays 1024 (create would grow the long side to ~1792 / 2K).
    assert resolve_edit_generation_size(1024, 1920, 1080) == (1024, 576, "16:9")
    # The 135mm frame is ~510px; resolution must stay on the 16:9 long-edge bucket, not "512".
    assert resolve_edit_generation_size(1024, 510, 287) == (1024, 576, "16:9")
    # 1:2 is outside the 7% window of 9:16. Edit still snaps instead of sending raw WxH.
    assert resolve_edit_generation_size(1024, 1000, 2000) == (576, 1024, "9:16")
    assert resolve_edit_generation_size(1024, 1024, 1024) == (1024, 1024, "1:1")
    assert resolve_edit_generation_size(1024, 1500, 1000) == (1024, 704, "3:2")
    assert resolve_edit_generation_size(10, 100, 100) == (64, 64, "1:1")


def test_fill_missing_dimension():
    from plugin.writer.images.images import _fill_missing_dimension

    assert _fill_missing_dimension(512, None, 16, 9) == (512, 288)
    assert _fill_missing_dimension(None, 288, 16, 9) == (512, 288)
    assert _fill_missing_dimension(7, 9, 16, 9) == (7, 9)
    assert _fill_missing_dimension(None, None, 16, 9) == (16, 9)
    assert _fill_missing_dimension(10, None, 0, 5) == (10, 5)


def test_write_temp_image_and_suffix():
    from plugin.writer.images.image_utils import suffix_for_image_bytes, write_temp_image

    assert suffix_for_image_bytes(b"\x89PNG\r\n\x1a\n") == ".png"
    assert suffix_for_image_bytes(b"\x89PNG") == ".png"
    assert suffix_for_image_bytes(b"\xff\xd8\xff") == ".jpg"
    assert suffix_for_image_bytes(b"GIF89a") == ".gif"
    assert suffix_for_image_bytes(b"RIFF\x00\x00\x00\x00WEBP") == ".webp"
    assert suffix_for_image_bytes(b"BM\x00\x00") == ".bmp"
    assert suffix_for_image_bytes(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>") == ".svg"
    assert suffix_for_image_bytes(b"<!DOCTYPE html><html><svg></svg></html>") == ".img"
    assert suffix_for_image_bytes(b"random-bytes") == ".img"

    path = write_temp_image(b"\x89PNG\r\n\x1a\nfake-png", suffix=".png")
    try:
        assert os.path.basename(path).startswith("wa-img-")
        assert path.endswith(".png")
        assert os.path.isfile(path)
    finally:
        os.unlink(path)


def test_write_temp_image_unlinks_on_write_failure(monkeypatch, tmp_path):
    import tempfile
    from plugin.writer.images.image_utils import write_temp_image

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    def _boom_fdopen(fd, *_args, **_kwargs):
        os.close(fd)
        raise OSError("disk full")

    monkeypatch.setattr(os, "fdopen", _boom_fdopen)
    with pytest.raises(OSError, match="disk full"):
        write_temp_image(b"\x89PNG\r\n\x1a\n", ".png")
    assert list(tmp_path.glob("wa-img-*")) == []


def test_temp_cleanup_on_failure():
    from plugin.writer.images.image_utils import EndpointImageProvider, IMAGE_DOWNLOAD_MAX_BYTES

    provider = EndpointImageProvider({"model": "test"}, None)

    with patch("plugin.writer.images.image_utils.sync_request", side_effect=RuntimeError("net error")):
        with pytest.raises(RuntimeError):
            provider._save_url("https://example.com/fail.png")

    huge_data = b"x" * (IMAGE_DOWNLOAD_MAX_BYTES + 1)
    with patch("plugin.writer.images.image_utils.sync_request", return_value=HttpResult(200, huge_data, "image/png")):
        with pytest.raises(RuntimeError) as exc_info:
            provider._save_url("https://example.com/huge.png")
        assert "exceeded" in str(exc_info.value)


def test_save_b64_rejects_oversized(monkeypatch, tmp_path):
    import glob
    import tempfile
    from plugin.writer.images.image_utils import EndpointImageProvider

    provider = EndpointImageProvider({"model": "test"}, None)
    monkeypatch.setattr("plugin.writer.images.image_utils.IMAGE_DOWNLOAD_MAX_BYTES", 100)
    # Isolate temp dir to tmp_path: globbing the shared system /tmp is flaky under pytest -n
    # because other xdist workers can create wa-img-* files there during this test.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    # 101 bytes raw base64 encoded
    raw = b"\x89PNG\r\n\x1a\n" + b"x" * 95
    b64_str = base64.b64encode(raw).decode()

    before = set(glob.glob(os.path.join(tempfile.gettempdir(), "wa-img-*")))
    with pytest.raises(RuntimeError, match="exceeded"):
        provider._save_b64(b64_str)
    after = set(glob.glob(os.path.join(tempfile.gettempdir(), "wa-img-*")))
    assert after == before
    assert not after


def test_save_b64_rejects_non_image_bytes():
    from plugin.writer.images.image_utils import EndpointImageProvider

    provider = EndpointImageProvider({"model": "test"}, None)

    # random bytes
    b64_random = base64.b64encode(b"random-bytes-not-an-image").decode()
    with pytest.raises(RuntimeError, match="not a recognized image format"):
        provider._save_b64(b64_random)

    # short HTML document
    b64_html = base64.b64encode(b"<!doctype html><html><body>not an image</body></html>").decode()
    with pytest.raises(RuntimeError, match="not a recognized image format"):
        provider._save_b64(b64_html)

    # valid PNG prefix still succeeds and ends in .png
    b64_png = base64.b64encode(b"\x89PNG\r\n\x1a\nvalid-png-content").decode()
    path = provider._save_b64(b64_png)
    try:
        assert path.endswith(".png")
        assert os.path.isfile(path)
    finally:
        if os.path.exists(path):
            os.unlink(path)


def test_fetch_image_url_returns_body_and_suffix_and_rejects_denylisted_type():
    from plugin.writer.images.image_utils import fetch_image_url

    png_bytes = b"\x89PNG\r\n\x1a\nfake-image-bytes"
    with patch(
        "plugin.writer.images.image_utils.sync_request",
        return_value=HttpResult(200, png_bytes, "image/png"),
    ) as mock_sync:
        body, suffix = fetch_image_url("https://example.com/pic.png")
    assert body == png_bytes
    assert suffix == ".png"
    assert mock_sync.call_args.kwargs["max_bytes"] == IMAGE_DOWNLOAD_MAX_BYTES

    # Denylisted Content-Type raises RuntimeError
    with patch(
        "plugin.writer.images.image_utils.sync_request",
        return_value=HttpResult(200, png_bytes, "text/html; charset=utf-8"),
    ):
        with pytest.raises(RuntimeError) as exc_info:
            fetch_image_url("https://example.com/error.html")
        assert "Invalid Content-Type" in str(exc_info.value)
