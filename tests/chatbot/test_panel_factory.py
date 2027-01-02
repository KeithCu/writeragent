"""Import-graph ownership tests for the sidebar factory (no UNO import)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from plugin.tests.testing_utils import DisposedException

_REPO_ROOT = Path(__file__).resolve().parents[2]
_FACTORY = _REPO_ROOT / "plugin" / "chatbot" / "panel_factory.py"
_DIALOG_VIEWS = _REPO_ROOT / "plugin" / "chatbot" / "dialog_views.py"
_SEND_HANDLERS = _REPO_ROOT / "plugin" / "chatbot" / "send_handlers.py"
_TOOL_LOOP = _REPO_ROOT / "plugin" / "chatbot" / "tool_loop.py"
_TOOL_LOOP_ACTIONS = _REPO_ROOT / "plugin" / "chatbot" / "tool_loop_actions.py"
_COMPACTION = _REPO_ROOT / "plugin" / "chatbot" / "compaction.py"

_NO_CTX_BUILDER = ("get_document_context_for_chat", "plugin.doc.document_helpers.get_document_context_for_chat")
_NO_FACTORY = ("plugin.chatbot.panel_factory", "panel_factory")


def _imported_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            names.add(module)
            for alias in node.names:
                names.add(alias.name)
                if module:
                    names.add("%s.%s" % (module, alias.name))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name)
    return names


def _calls_name(path: Path, func_name: str) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id == func_name:
            return True
        if isinstance(func, ast.Attribute) and func.attr == func_name:
            return True
    return False


_IMPORT_BOUNDARY_CASES = [
    # Factory wires XDL/controls; document context belongs to ChatSession / send / tool_loop.
    (_FACTORY, _NO_CTX_BUILDER, "get_document_context_for_chat"),
    # Dialog views must stay decoupled from the chat tool loop.
    (_DIALOG_VIEWS, ("plugin.chatbot.tool_loop", "tool_loop"), None),
    # Send / mid-loop refresh go through ChatSession.refresh_document_context, not panel_factory or the builder.
    (_SEND_HANDLERS, _NO_FACTORY, None),
    (_TOOL_LOOP, _NO_FACTORY, None),
    (_TOOL_LOOP_ACTIONS, _NO_FACTORY, None),
    (_SEND_HANDLERS, _NO_CTX_BUILDER, None),
    (_TOOL_LOOP, _NO_CTX_BUILDER, None),
    (_TOOL_LOOP_ACTIONS, _NO_CTX_BUILDER, None),
    # Compaction is pure; it runs from both the sidebar and the headless path.
    (_COMPACTION, ("uno", "plugin.chatbot.panel", "panel", "plugin.chatbot.tool_loop", "tool_loop", "llm_request_lane"), "llm_request_lane"),
]


@pytest.mark.parametrize(
    ("path", "forbidden", "check_call"),
    _IMPORT_BOUNDARY_CASES,
    ids=[
        f"{p.stem}-{'no_ctx_builder' if f is _NO_CTX_BUILDER else 'no_factory' if f is _NO_FACTORY else f[0]}"
        for p, f, _c in _IMPORT_BOUNDARY_CASES
    ],
)
def test_module_import_boundaries(path: Path, forbidden: tuple[str, ...], check_call: str | None) -> None:
    """Guard chatbot module layering boundaries (factory, views, send/tool_loop, compaction)."""
    imported = _imported_names(path)
    for name in forbidden:
        assert name not in imported
    if check_call is not None:
        assert not _calls_name(path, check_call)


@pytest.mark.parametrize(
    ("rel_path", "logger_name"),
    [
        ("plugin/chatbot/panel_factory.py", "plugin.chatbot.panel_factory"),
        ("plugin/librepy/panel_factory.py", "plugin.librepy.panel_factory"),
    ],
)
def test_panel_factory_logger_name_is_explicit(rel_path: str, logger_name: str) -> None:
    # LibreOffice loads these as UNO components where __name__ is not under
    # plugin.*, so getLogger(__name__) would route records away from the debug log.
    src = (_REPO_ROOT / rel_path).read_text(encoding="utf-8")
    assert "getLogger(__name__)" not in src
    assert f'logging.getLogger("{logger_name}")' in src


def _thin_panel_element():
    from plugin.chatbot.panel_factory import ChatPanelElement

    el = object.__new__(ChatPanelElement)
    el.send_listener = None
    el.toolpanel = None
    el.m_panelRootWindow = None
    el.rich_text_widget = None
    el._released = False
    el._in_refresh_controls = False
    el._painted_models = {}
    el.frame_session = None
    el.doc_session = None
    el.web_session = None
    el.librarian_session = None
    el._rich_control_listener = None
    el.xFrame = None
    el._last_mode_labels = None
    el._current_mode = ""
    el._doc_type_label = "unknown"
    el._doc_type_title = "Unknown"
    el._doc_uno_services = frozenset()
    el._session_model = None
    return el


def test_setup_sessions_passes_panel_ctx_into_seeded_prompt():
    """The seed must match refresh: vision, peer, and profile injection need ctx."""
    from unittest.mock import MagicMock, patch

    el = _thin_panel_element()
    el.ctx = object()
    model = MagicMock()
    model.getURL.return_value = ""

    with (
        patch(
            "plugin.chatbot.panel_factory.get_chat_system_prompt_for_document",
            return_value="SEEDED",
        ) as prompt,
        patch("plugin.chatbot.panel_factory.get_document_property", return_value=None),
        patch("plugin.chatbot.panel_factory.set_document_property"),
        patch("plugin.chatbot.chat_session.ChatSession", return_value=MagicMock()),
    ):
        el._setup_sessions(model, "extra")

    prompt.assert_called_once_with(model, "extra", ctx=el.ctx)


def _save_as_sessions(tmp_path, props: dict, url: str):
    """Run _setup_sessions against a temp history db. Returns (element, history getter)."""
    from unittest.mock import MagicMock, patch

    from plugin.chatbot.history_db import get_chat_history

    el = _thin_panel_element()
    el.ctx = object()
    model = MagicMock()
    model.getURL.return_value = url
    db_path = str(tmp_path / "writeragent_history.db")

    def _get(_model, name, default=None):
        return props.get(name, default)

    def _set(_model, name, value):
        props[name] = value

    def _history(session_id, path=None):
        return get_chat_history(session_id, db_path)

    with (
        patch("plugin.chatbot.panel_factory.get_chat_system_prompt_for_document", return_value="SEEDED"),
        patch("plugin.chatbot.panel_factory.get_document_property", side_effect=_get),
        patch("plugin.chatbot.panel_factory.set_document_property", side_effect=_set),
        patch("plugin.chatbot.history_db.get_chat_history", side_effect=_history),
        patch("plugin.chatbot.chat_session.ChatSession", return_value=MagicMock()),
    ):
        el._setup_sessions(model, "")
    return get_chat_history


def test_setup_sessions_save_as_same_id_does_not_clear_history(tmp_path):
    """A regenerated id that already matches the stored id must not wipe that chat."""
    import hashlib

    new_url = "file:///tmp/copy.odt"
    new_id = hashlib.sha256(new_url.encode("utf-8")).hexdigest()
    props = {
        "WriterAgentSessionID": new_id,
        "WriterAgentSessionURL": "file:///tmp/original.odt",
    }
    db_path = str(tmp_path / "writeragent_history.db")
    from plugin.chatbot.history_db import get_chat_history

    get_chat_history(new_id, db_path).replace_messages(
        [{"role": "user", "content": "only copy", "tool_calls": [{"id": "call-1"}]}]
    )
    history = _save_as_sessions(tmp_path, props, new_url)
    assert props["WriterAgentSessionID"] == new_id
    assert props["WriterAgentSessionURL"] == new_url
    msgs = history(new_id, db_path).get_messages()
    assert msgs == [{"role": "user", "content": "only copy", "tool_calls": [{"id": "call-1"}]}]


def test_setup_sessions_missing_session_url_forks_url_hash_id(tmp_path):
    """A copied file with a 64-hex id and no SessionURL must not keep the original chat id."""
    import hashlib

    from plugin.chatbot.history_db import get_chat_history

    old_url = "file:///tmp/original.odt"
    new_url = "file:///tmp/copy.odt"
    old_id = hashlib.sha256(old_url.encode("utf-8")).hexdigest()
    new_id = hashlib.sha256(new_url.encode("utf-8")).hexdigest()
    props = {"WriterAgentSessionID": old_id}
    db_path = str(tmp_path / "writeragent_history.db")
    get_chat_history(old_id, db_path).add_message("user", "from original")
    get_chat_history(old_id + "_web", db_path).add_message("user", "from web original")
    history = _save_as_sessions(tmp_path, props, new_url)
    assert props["WriterAgentSessionID"] == new_id
    assert props["WriterAgentSessionURL"] == new_url
    assert history(old_id, db_path).get_messages()[0]["content"] == "from original"
    assert history(new_id, db_path).get_messages()[0]["content"] == "from original"
    assert history(new_id + "_web", db_path).get_messages()[0]["content"] == "from web original"


def test_setup_sessions_fork_failure_keeps_old_id(tmp_path, monkeypatch):
    """A failed fork keeps the old id and leaves the URL unstamped so the next open retries."""
    import hashlib

    import plugin.chatbot.history_db

    old_url = "file:///tmp/original.odt"
    new_url = "file:///tmp/copy.odt"
    old_id = hashlib.sha256(old_url.encode("utf-8")).hexdigest()
    props = {"WriterAgentSessionID": old_id}

    def failing_fork(old, new, *, reopening):
        raise OSError("Permission denied")

    monkeypatch.setattr(plugin.chatbot.history_db, "fork_doc_chat_history", failing_fork)

    _save_as_sessions(tmp_path, props, new_url)

    assert props["WriterAgentSessionID"] == old_id
    assert "WriterAgentSessionURL" not in props


def test_setup_sessions_untitled_uuid_keeps_history_on_first_save(tmp_path):
    """The first save of an untitled document keeps its UUID chat."""
    import hashlib
    import uuid

    from plugin.chatbot.history_db import get_chat_history

    new_url = "file:///tmp/first-save.odt"
    session_id = str(uuid.uuid4())
    url_id = hashlib.sha256(new_url.encode("utf-8")).hexdigest()
    props = {"WriterAgentSessionID": session_id}
    db_path = str(tmp_path / "writeragent_history.db")
    get_chat_history(session_id, db_path).add_message("user", "untitled chat")
    history = _save_as_sessions(tmp_path, props, new_url)
    assert props["WriterAgentSessionID"] == session_id
    assert props["WriterAgentSessionURL"] == new_url
    assert history(session_id, db_path).get_messages()[0]["content"] == "untitled chat"
    assert history(url_id, db_path).get_messages() == []


def test_setup_sessions_save_as_copies_once(tmp_path):
    """A real URL change copies history once; a second setup does not duplicate it."""
    import hashlib

    from plugin.chatbot.history_db import get_chat_history

    old_url = "file:///tmp/original.odt"
    new_url = "file:///tmp/copy.odt"
    old_id = hashlib.sha256(old_url.encode("utf-8")).hexdigest()
    new_id = hashlib.sha256(new_url.encode("utf-8")).hexdigest()
    props = {"WriterAgentSessionID": old_id, "WriterAgentSessionURL": old_url}
    db_path = str(tmp_path / "writeragent_history.db")
    get_chat_history(old_id, db_path).replace_messages(
        [{"role": "assistant", "content": "kept", "tool_calls": [{"id": "call-9"}]}]
    )
    history = _save_as_sessions(tmp_path, props, new_url)
    assert props["WriterAgentSessionID"] == new_id
    assert props["WriterAgentSessionURL"] == new_url
    copied = history(new_id, db_path).get_messages()
    assert copied == [{"role": "assistant", "content": "kept", "tool_calls": [{"id": "call-9"}]}]
    assert history(old_id, db_path).get_messages() == copied
    history_again = _save_as_sessions(tmp_path, props, new_url)
    assert history_again(new_id, db_path).get_messages() == copied


def test_disposing_swallows_disposed_focus_restore():
    from unittest.mock import MagicMock

    el = _thin_panel_element()
    el.frame_session = MagicMock()
    el.frame_session.release_panel.side_effect = DisposedException("bridge gone")
    el.disposing(None)
    assert el.rich_text_widget is None


def test_disposing_unsubscribes_config_changed():
    from unittest.mock import MagicMock, patch

    el = _thin_panel_element()
    bus = MagicMock()
    with patch("plugin.framework.event_bus.get_event_bus", return_value=bus):
        el.disposing(None)
        bus.unsubscribe.assert_any_call("config:changed", el._refresh_controls_from_config)
        bus.unsubscribe.assert_any_call("keystore:unlocked", el._on_keystore_unlocked)


def test_disposing_swallows_disposed_remove_window_listener():
    from unittest.mock import MagicMock

    el = _thin_panel_element()
    root = MagicMock()
    root.removeWindowListener.side_effect = DisposedException("window gone")
    tp = MagicMock()
    tp.resize_listener = MagicMock()
    el.toolpanel = tp
    el.m_panelRootWindow = root
    el.disposing(None)
    root.removeWindowListener.assert_called_once()


def test_initialize_extension_paths_hops_impl_not_self():
    """Dummy-N path init hops the body; must not self-call (TESTING=1 inline)."""
    from unittest.mock import patch
    from plugin.chatbot import panel_factory as pf

    pf._paths_initialized = False
    try:
        with (
            patch("plugin.framework.queue_executor.main.is_current", return_value=False),
            patch("plugin.framework.queue_executor.main.call") as hop,
        ):
            hop.return_value = None
            pf.initialize_extension_paths(object())
        hop.assert_called_once()
        impl = hop.call_args[0][0]
        assert impl is not pf.initialize_extension_paths
        assert impl.__name__ == "_impl"
    finally:
        pf._paths_initialized = False


def test_initialize_extension_paths_inline_hop_does_not_recurse():
    """TESTING=1 inlines call on Dummy-N; must not stack-overflow."""
    from unittest.mock import patch
    from plugin.chatbot import panel_factory as pf

    pf._paths_initialized = False
    try:
        with patch("plugin.framework.queue_executor.main.is_current", return_value=False), patch(
            "plugin.framework.queue_executor.main.call",
            side_effect=lambda fn, *args, timeout=None, bound_scope=None, **kwargs: fn(*args, **kwargs),
        ), patch.object(pf, "get_extension_path", return_value="/tmp/ext"), patch.object(
            pf, "init_logging"
        ), patch(
            "plugin.writer.locale.ai_grammar_proofreader.ensure_writeragent_proofreader_configured"
        ):
            pf.initialize_extension_paths(object())
        assert pf._paths_initialized is True
    finally:
        pf._paths_initialized = False


def test_panel_root_window_uses_element_ctx():
    from unittest.mock import MagicMock, patch

    el = _thin_panel_element()
    el.ctx = MagicMock(name="element-ctx")
    el.xParentWindow = MagicMock()
    el.xParentWindow.getPosSize.return_value = MagicMock(Height=400, Width=200)
    window = MagicMock()
    window.getPosSize.return_value = MagicMock(Height=400, Width=800)
    provider = MagicMock()
    provider.createContainerWindow.return_value = window
    el.ctx.getServiceManager.return_value.createInstanceWithContext.return_value = provider

    with patch("plugin.chatbot.panel_factory.get_extension_url", return_value="file:///ext") as url:
        el._getOrCreatePanelRootWindow()

    url.assert_called_once_with(el.ctx)
    create = el.ctx.getServiceManager.return_value.createInstanceWithContext
    create.assert_called_once()
    assert create.call_args[0][1] is el.ctx


def test_release_live_sidebar_keeps_the_newer_window(monkeypatch):
    from unittest.mock import MagicMock

    from plugin.chatbot.panel_factory import release_live_sidebar
    import plugin.doc.live_panels as live_panels
    from plugin.doc.live_panels import get_live_panel, register_live_panel
    from plugin.framework.frame_session import FrameSession, reset_frame_sessions

    monkeypatch.setattr(live_panels, "_PANELS", {})
    reset_frame_sessions()
    first = _thin_panel_element()
    second = _thin_panel_element()
    first._live_panel_uid = "shared"
    second._live_panel_uid = "shared"
    first_query = MagicMock(name="first-query")
    second_query = MagicMock(name="second-query")
    first.send_listener = MagicMock()
    first_session = FrameSession(MagicMock(name="frame-a"), "shared")
    second_session = FrameSession(MagicMock(name="frame-b"), "shared")
    first.frame_session = first_session
    second.frame_session = second_session
    first_session.bind_panel(first)
    second_session.bind_panel(second)
    first_session.set_focus_pin(first_query)
    second_session.set_focus_pin(second_query)
    register_live_panel("shared", second)
    try:
        release_live_sidebar(first, first_query)
        assert get_live_panel("shared") is second
        assert second_session.focus_pin is second_query
        assert first_session.focus_pin is None
        first.send_listener.disposing.assert_called_once_with(None)
        release_live_sidebar(second, second_query)
        assert get_live_panel("shared") is None
        assert second_session.focus_pin is None
    finally:
        reset_frame_sessions()


def test_get_real_interface_create_goes_through_main_thread_hop():
    """getRealInterface must hop create so Dummy-N never calls get_extension_url."""
    from unittest.mock import MagicMock, patch

    el = _thin_panel_element()
    el.ctx = MagicMock()
    el.xParentWindow = MagicMock()
    el.ResourceURL = "private:resource/ChatPanel"
    panel = MagicMock()

    def fake_hop(fn, *args, **kwargs):
        el.toolpanel = panel
        return None

    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=False),
        patch("plugin.framework.queue_executor.main.call", side_effect=fake_hop),
    ):
        result = el.getRealInterface()
    assert result is panel


def test_get_real_interface_create_runs_path_init_on_hop():
    from unittest.mock import MagicMock, patch

    el = _thin_panel_element()
    el.ctx = MagicMock()
    el.xParentWindow = MagicMock()
    el.ResourceURL = "private:resource/ChatPanel"
    root = MagicMock()
    panel = MagicMock()

    with patch(
        "plugin.framework.queue_executor.main.call",
        side_effect=lambda fn, *args, **kwargs: fn(*args, **kwargs),
    ), patch("plugin.chatbot.panel_factory.initialize_extension_paths") as init, patch(
        "plugin.chatbot.panel_factory.apply_deck_icons"
    ) as deck_icons, patch.object(
        el, "_getOrCreatePanelRootWindow", return_value=root
    ), patch(
        "plugin.chatbot.panel_factory.ChatToolPanel", return_value=panel
    ), patch(
        "plugin.chatbot.panel_factory.wire_chatpanel_controls"
    ):
        result = el.getRealInterface()
    init.assert_called_once_with(el.ctx)
    deck_icons.assert_called_once_with(el.ctx)
    assert result is panel


def test_get_real_interface_skips_hop_when_panel_exists():
    from unittest.mock import MagicMock, patch

    el = _thin_panel_element()
    existing = MagicMock()
    el.toolpanel = existing
    with patch("plugin.framework.queue_executor.main.call") as hop:
        result = el.getRealInterface()
    hop.assert_not_called()
    assert result is existing


def test_sidebar_text_combo_lists_warm_catalog_after_lru():
    """Warm catalog populates OpenRouter text combo after LRU entries without UI-thread HTTP."""
    from unittest.mock import MagicMock, patch

    from plugin.chatbot.config_ui_helpers import populate_combobox_with_lru

    endpoint = "https://openrouter.ai/api"
    el = _thin_panel_element()
    el.ctx = MagicMock()
    el._in_refresh_controls = False
    el.m_panelRootWindow = MagicMock()
    el._update_backend_indicator = MagicMock()
    model_selector = MagicMock()
    model_selector.getItemCount.return_value = 0
    image_selector = MagicMock()

    def get_optional(_root, name):
        if name == "model_selector":
            return model_selector
        if name == "image_model_selector":
            return image_selector
        return None

    def get_cfg(key):
        if key == f"model_lru@{endpoint}":
            return ["x/lru"]
        return ""

    with patch("plugin.chatbot.panel_factory.memo_text_models_or_fetch", return_value=["vendor/a", "vendor/b"]), \
         patch("plugin.chatbot.panel_factory.memo_image_models_or_fetch", return_value=["img"]), \
         patch("plugin.chatbot.config_ui_helpers.populate_combobox_with_lru", wraps=populate_combobox_with_lru) as pop, \
         patch("plugin.chatbot.config_ui_helpers.get_config", side_effect=get_cfg), \
         patch("plugin.chatbot.config_ui_helpers.has_api_key_for_endpoint", return_value=True), \
         patch("plugin.chatbot.config_ui_helpers.get_provider_defaults", return_value={}), \
         patch("plugin.chatbot.config_ui_helpers.merge_provider_default_models"), \
         patch("plugin.chatbot.panel_factory.get_text_model", return_value="x/lru"), \
         patch("plugin.chatbot.panel_factory.get_image_model", return_value="img"), \
         patch("plugin.chatbot.panel_factory.get_config", return_value=""), \
         patch("plugin.chatbot.panel_factory.get_current_endpoint", return_value=endpoint), \
         patch("plugin.chatbot.panel_factory.get_optional_control", side_effect=get_optional), \
         patch("plugin.framework.client.requests.sync_request") as mock_sync:
        el._wire_model_selectors({"model_selector": model_selector, "image_model_selector": image_selector})
        el._refresh_controls_from_config()

    mock_sync.assert_not_called()
    text_calls = [call for call in pop.call_args_list if call.args[0] is model_selector]
    image_calls = [call for call in pop.call_args_list if call.args[0] is image_selector]
    assert text_calls and image_calls
    assert all("model_lru" in call.args for call in text_calls)
    assert all("image_model_lru" in call.args for call in image_calls)

    items = list(model_selector.addItems.call_args.args[0])
    assert items.index("x/lru") < items.index("vendor/a")
    assert items.index("x/lru") < items.index("vendor/b")


def test_cold_catalog_repaints_after_background_fetch_and_keeps_typed_text():
    """Cold background fetch repaints the text combo while preserving uncommitted typed text."""
    from unittest.mock import MagicMock, patch

    from plugin.chatbot.config_ui_helpers import populate_combobox_with_lru

    endpoint = "http://localhost:11434"
    el = _thin_panel_element()
    el.ctx = MagicMock()
    el._in_refresh_controls = False
    el._released = False
    el.m_panelRootWindow = MagicMock()
    el._update_backend_indicator = MagicMock()
    model_selector = MagicMock()
    model_selector.getModel.return_value = MagicMock()
    combo_state = {"text": "", "items": [], "sel": (0, 0)}

    def get_text():
        return combo_state["text"]

    def set_text(val):
        if val != combo_state["text"]:
            combo_state["sel"] = (0, 0)
        combo_state["text"] = val

    def get_selection():
        return combo_state["sel"]

    def set_selection(sel):
        combo_state["sel"] = sel

    def remove_items(start, count):
        if count:
            combo_state["items"][start : start + count] = []

    def add_items(items, pos):
        combo_state["items"][pos:pos] = list(items)

    model_selector.getText.side_effect = get_text
    model_selector.setText.side_effect = set_text
    model_selector.getSelection.side_effect = get_selection
    model_selector.setSelection.side_effect = set_selection
    model_selector.getItemCount.side_effect = lambda: len(combo_state["items"])
    model_selector.removeItems.side_effect = remove_items
    model_selector.addItems.side_effect = add_items

    captured_callbacks = []

    def fake_memo(_ep, on_fetched, *, task_name):
        captured_callbacks.append(on_fetched)
        return None

    with patch("plugin.chatbot.panel_factory.memo_text_models_or_fetch", side_effect=fake_memo), \
         patch("plugin.chatbot.config_ui_helpers.populate_combobox_with_lru", wraps=populate_combobox_with_lru), \
         patch("plugin.chatbot.config_ui_helpers.get_config", return_value=[]), \
         patch("plugin.chatbot.config_ui_helpers.get_provider_defaults", return_value={}), \
         patch("plugin.chatbot.config_ui_helpers.merge_provider_default_models"), \
         patch("plugin.chatbot.config_ui_helpers.save") as mock_save, \
         patch("plugin.chatbot.panel_factory.get_text_model", return_value="llama3"), \
         patch("plugin.chatbot.panel_factory.set_text_model") as mock_set_text_model, \
         patch("plugin.chatbot.panel_factory.get_current_endpoint", return_value=endpoint) as mock_ep, \
         patch("plugin.chatbot.panel_factory.get_optional_control", return_value=model_selector):
        el._populate_model_combos(model_selector, None)
        assert "vendor/a" not in combo_state["items"]
        assert len(captured_callbacks) == 1

        combo_state["text"] = "mid-typing/"
        combo_state["sel"] = (4, 4)
        model_selector.setText.reset_mock()
        mock_set_text_model.reset_mock()
        captured_callbacks[0](["vendor/a"])

        assert "vendor/a" in combo_state["items"]
        assert combo_state["text"] == "mid-typing/"
        assert combo_state["sel"] == (4, 4)
        assert "mid-typing/" not in combo_state["items"]
        model_selector.setText.assert_not_called()
        mock_save.assert_not_called()
        mock_set_text_model.assert_not_called()

        # Empty box shows the stored model.
        combo_state["text"] = ""
        captured_callbacks[0](["vendor/a"])
        assert combo_state["text"] == "llama3"

        # Endpoint changed before callback -> no-op.
        combo_state["items"] = ["only-before"]
        mock_ep.return_value = "http://localhost:1234"
        captured_callbacks[0](["vendor/other"])
        assert combo_state["items"] == ["only-before"]

        # Panel released before callback -> no-op.
        mock_ep.return_value = endpoint
        el._released = True
        captured_callbacks[0](["vendor/released"])
        assert combo_state["items"] == ["only-before"]


def test_opening_the_sidebar_before_the_catalog_arrives_keeps_the_saved_chat_model():
    """The first fill must not store a recent-list fallback; a model the user picks is stored."""
    from unittest.mock import MagicMock, patch

    # NVIDIA serves this id, but DEFAULT_MODELS lists it only under other providers.
    saved = "openai/gpt-oss-20b"
    endpoint = "https://integrate.api.nvidia.com"
    el = _thin_panel_element()
    selector = MagicMock()
    selector.getItemCount.return_value = 0
    selector.getText.return_value = ""

    with patch("plugin.chatbot.panel_factory.memo_text_models_or_fetch", return_value=None), \
         patch("plugin.chatbot.config_ui_helpers.get_config", return_value=["z/recent"]), \
         patch("plugin.chatbot.config_ui_helpers.has_api_key_for_endpoint", return_value=True), \
         patch("plugin.chatbot.config_ui_helpers.get_text_model", return_value=saved), \
         patch("plugin.chatbot.config_ui_helpers.get_current_endpoint", return_value=endpoint), \
         patch("plugin.chatbot.config_ui_helpers.save") as mock_save, \
         patch("plugin.chatbot.panel_factory.get_text_model", return_value=saved), \
         patch("plugin.chatbot.panel_factory.set_text_model") as mock_set_text_model, \
         patch("plugin.chatbot.panel_factory.get_current_endpoint", return_value=endpoint):
        el._wire_model_selectors({"model_selector": selector})
        mock_set_text_model.assert_not_called()
        selector.setText.assert_called_with(saved)

        selector.getText.return_value = "z/recent"
        selector.addItemListener.call_args.args[0].itemStateChanged(MagicMock())
        assert mock_save.call_args.args[0]["text_model"] == "z/recent"


def test_cold_image_catalog_repaints_after_background_fetch_and_keeps_typed_text():
    """Cold background fetch repaints the image combo while preserving typed text and handling empty catalogs."""
    from unittest.mock import MagicMock, patch

    endpoint = "https://api.anthropic.com"
    el = _thin_panel_element()
    el.ctx = MagicMock()
    el._in_refresh_controls = False
    el._released = False
    el.m_panelRootWindow = MagicMock()
    el._update_backend_indicator = MagicMock()
    image_selector = MagicMock()
    image_selector.getModel.return_value = MagicMock()
    combo_state = {"text": "", "items": [], "sel": (0, 0)}

    def get_text():
        return combo_state["text"]

    def set_text(val):
        if val != combo_state["text"]:
            combo_state["sel"] = (0, 0)
        combo_state["text"] = val

    def get_selection():
        return combo_state["sel"]

    def set_selection(sel):
        combo_state["sel"] = sel

    def remove_items(start, count):
        if count:
            combo_state["items"][start : start + count] = []

    def add_items(items, pos):
        combo_state["items"][pos:pos] = list(items)

    image_selector.getText.side_effect = get_text
    image_selector.setText.side_effect = set_text
    image_selector.getSelection.side_effect = get_selection
    image_selector.setSelection.side_effect = set_selection
    image_selector.getItemCount.side_effect = lambda: len(combo_state["items"])
    image_selector.removeItems.side_effect = remove_items
    image_selector.addItems.side_effect = add_items

    captured_callbacks = []

    def fake_memo(_ep, on_fetched, *, task_name):
        captured_callbacks.append(on_fetched)
        return None

    with patch("plugin.chatbot.panel_factory.memo_image_models_or_fetch", side_effect=fake_memo), \
         patch("plugin.chatbot.config_ui_helpers.get_config", return_value=[]), \
         patch("plugin.chatbot.config_ui_helpers.has_api_key_for_endpoint", return_value=True), \
         patch("plugin.chatbot.config_ui_helpers.get_provider_defaults", return_value={}), \
         patch("plugin.chatbot.config_ui_helpers.merge_provider_default_models"), \
         patch("plugin.chatbot.config_ui_helpers.save") as mock_save, \
         patch("plugin.chatbot.panel_factory.get_text_model", return_value="claude-sonnet-4"), \
         patch("plugin.chatbot.panel_factory.get_image_model", return_value=""), \
         patch("plugin.chatbot.config_ui_helpers.get_image_model", return_value=""), \
         patch("plugin.chatbot.panel_factory.set_image_model") as mock_set_image_model, \
         patch("plugin.chatbot.panel_factory.get_current_endpoint", return_value=endpoint) as mock_ep, \
         patch("plugin.chatbot.panel_factory.get_optional_control", return_value=image_selector):
        el._populate_model_combos(None, image_selector)
        assert combo_state["items"] == ["(Connection failed)"]
        assert "(Enter API Key to load models)" not in combo_state["items"]
        assert len(captured_callbacks) == 1

        # Typed text is preserved across repaint.
        combo_state["text"] = "mid-typing/"
        combo_state["sel"] = (4, 4)
        image_selector.setText.reset_mock()
        mock_set_image_model.reset_mock()
        captured_callbacks[0](["vendor/img"])

        assert "vendor/img" in combo_state["items"]
        assert combo_state["text"] == "mid-typing/"
        assert combo_state["sel"] == (4, 4)
        image_selector.setText.assert_not_called()
        mock_save.assert_not_called()
        mock_set_image_model.assert_not_called()

        # Placeholder in box when fetch completes with no image models -> shows endpoint empty-image placeholder.
        combo_state["text"] = "(Connection failed)"
        captured_callbacks[0]([])
        assert combo_state["items"] == ["(No image models on this endpoint)"]
        assert combo_state["text"] == "(No image models on this endpoint)"

        # Endpoint changed before callback -> no-op.
        combo_state["items"] = ["only-before"]
        mock_ep.return_value = "http://localhost:1234"
        captured_callbacks[0](["vendor/other-img"])
        assert combo_state["items"] == ["only-before"]

        # Panel released before callback -> no-op.
        mock_ep.return_value = endpoint
        el._released = True
        captured_callbacks[0](["vendor/released-img"])
        assert combo_state["items"] == ["only-before"]


def test_populate_model_combos_uncached_keystore_paints_fetched_list():
    """Uncached keystore ref skips keyring read on UI thread and repaints full list via on_fetched."""
    from unittest.mock import MagicMock, patch

    import plugin.framework.client.model_fetcher as mf
    from plugin.chatbot.config_ui_helpers import populate_combobox_with_lru

    endpoint = "https://api.anthropic.com/v1"
    fetched_ids = [f"claude-model-{i}" for i in range(14)]
    body = {"data": [{"id": mid, "type": "model"} for mid in fetched_ids]}

    el = _thin_panel_element()
    el.ctx = MagicMock()
    el._in_refresh_controls = False
    el._released = False
    el.m_panelRootWindow = MagicMock()
    model_selector = MagicMock()
    model_selector.getModel.return_value = MagicMock()
    combo_state = {"text": "", "items": [], "sel": (0, 0)}
    model_selector.getText.side_effect = lambda: combo_state["text"]
    model_selector.setText.side_effect = lambda val: combo_state.__setitem__("text", val)
    model_selector.getSelection.side_effect = lambda: combo_state["sel"]
    model_selector.setSelection.side_effect = lambda sel: combo_state.__setitem__("sel", sel)
    model_selector.getItemCount.side_effect = lambda: len(combo_state["items"])
    model_selector.removeItems.side_effect = lambda s, c: combo_state["items"].__delitem__(slice(s, s + c)) if c else None
    model_selector.addItems.side_effect = lambda items, pos: combo_state["items"].__setitem__(slice(pos, pos), list(items))

    cached_in_keystore = {"value": False}
    jobs = []
    posted = []

    def fake_get_key(_slot: str) -> str:
        cached_in_keystore["value"] = True
        return "sk-ant-secret"

    mf._catalog_memos.clear()
    mf._catalog_fetch_waiters.clear()
    try:
        with patch.object(mf, "api_key_needs_keystore_read", side_effect=lambda _s: not cached_in_keystore["value"]), \
             patch.object(mf, "has_api_key_for_endpoint", return_value=True), \
             patch.object(mf, "get_api_key_for_endpoint", side_effect=fake_get_key) as mock_get_key, \
             patch.object(mf, "get_config", return_value=""), \
             patch.object(mf, "run_in_background", side_effect=lambda fn, **_kw: jobs.append(fn)), \
             patch.object(mf.main, "post", side_effect=lambda fn: posted.append(fn)), \
             patch("plugin.framework.client.requests.sync_request", return_value=body), \
             patch("plugin.chatbot.config_ui_helpers.populate_combobox_with_lru", wraps=populate_combobox_with_lru), \
             patch("plugin.chatbot.config_ui_helpers.get_config", return_value=[]), \
             patch("plugin.chatbot.config_ui_helpers.has_api_key_for_endpoint", return_value=True), \
             patch("plugin.chatbot.config_ui_helpers.get_provider_defaults", return_value={"text_model": "claude-sonnet-4-20250514"}), \
             patch("plugin.chatbot.config_ui_helpers.merge_provider_default_models"), \
             patch("plugin.chatbot.panel_factory.get_text_model", return_value="claude-sonnet-4-20250514"), \
             patch("plugin.chatbot.panel_factory.set_text_model"), \
             patch("plugin.chatbot.panel_factory.get_current_endpoint", return_value=endpoint), \
             patch("plugin.chatbot.panel_factory.get_optional_control", return_value=model_selector):
            el._populate_model_combos(model_selector, None)
            mock_get_key.assert_not_called()
            assert len(jobs) == 1
            assert all(mid not in combo_state["items"] for mid in fetched_ids)

            jobs[0]()
            assert len(posted) == 1
            posted[0]()

        for mid in fetched_ids:
            assert mid in combo_state["items"]
    finally:
        mf._catalog_memos.clear()
        mf._catalog_fetch_waiters.clear()


def test_refresh_mode_selector_disposed_still_updates_backend_indicator():
    from unittest.mock import MagicMock, patch

    el = _thin_panel_element()
    el.ctx = MagicMock()
    el._in_refresh_controls = False
    root = MagicMock()

    def get_control(name):
        if name == "chat_mode_selector":
            return MagicMock()
        return None

    root.getControl.side_effect = get_control
    el.m_panelRootWindow = root
    el._update_backend_indicator = MagicMock()
    with patch("plugin.chatbot.config_ui_helpers.populate_combobox_with_lru"), patch("plugin.chatbot.panel_factory.get_text_model", return_value="m"), patch(
        "plugin.chatbot.panel_factory.get_config", return_value=""
    ), patch(
        "plugin.chatbot.panel_factory.get_current_endpoint", return_value=""
    ), patch(
        "plugin.chatbot.panel_factory.get_optional_control",
        side_effect=lambda _root, name: MagicMock() if name == "chat_mode_selector" else None,
    ), patch.object(
        el, "get_document_model", side_effect=DisposedException("model disposed")
    ):
        el._refresh_controls_from_config()
    el._update_backend_indicator.assert_called_once_with(root)


@pytest.mark.parametrize(
    ("initial_state", "model_side_effect", "expected_calls"),
    [
        pytest.param(0, None, [(1,)], id="syncs-stale-off-to-on"),
        pytest.param(1, None, [], id="skips-when-already-matched"),
        pytest.param(0, RuntimeError("model read fail"), [(1,)], id="continues-after-model-read-failure"),
    ],
)
def test_refresh_controls_chk_voice_sync(initial_state, model_side_effect, expected_calls):
    """_refresh_controls_from_config syncs chk_voice from audio.tts_enabled even if model read fails."""
    from unittest.mock import MagicMock, call, patch

    el = _thin_panel_element()
    el.ctx = MagicMock()
    el._in_refresh_controls = False
    root = MagicMock()
    el.m_panelRootWindow = root
    el._update_backend_indicator = MagicMock()

    chk = MagicMock()
    chk.getState.return_value = initial_state
    chk.setState = MagicMock()

    def get_optional(_root, name):
        return chk if name == "chk_voice" else None

    with patch("plugin.chatbot.config_ui_helpers.populate_combobox_with_lru"), patch("plugin.chatbot.panel_factory.get_text_model", return_value="m", side_effect=model_side_effect), patch(
        "plugin.chatbot.panel_factory.get_config",
        side_effect=lambda key: True if key == "audio.tts_enabled" else "",
    ), patch("plugin.chatbot.panel_factory.get_current_endpoint", return_value=""), patch(
        "plugin.chatbot.panel_factory.get_optional_control",
        side_effect=get_optional,
    ):
        el._refresh_controls_from_config()

    assert not el._in_refresh_controls
    assert chk.setState.call_args_list == [call(*args) for args in expected_calls]
    el._update_backend_indicator.assert_called_once_with(root)


def test_header_third_button_is_writer_latex_calc_python_else_hidden():
    from unittest.mock import patch

    from plugin.chatbot.panel_factory import header_third_button_kind

    with patch("plugin.framework.doc_type.is_calc", side_effect=lambda model: model == "calc"), patch(
        "plugin.framework.doc_type.is_writer", side_effect=lambda model: model == "writer"
    ):
        assert header_third_button_kind("writer") == "latex"
        assert header_third_button_kind("calc") == "python_cell"
        assert header_third_button_kind("draw") == ""
        assert header_third_button_kind("impress") == ""


def test_refresh_restores_mode_captured_before_populate():
    """populate resets the combo to Chat. Refresh must put the prior mode back."""
    from unittest.mock import MagicMock, patch

    from plugin.chatbot.chat_sidebar_mode import CHAT_MODE_LIBRARIAN, sidebar_mode_flags_for_doc_type

    el = _thin_panel_element()
    el.ctx = MagicMock()
    el._in_refresh_controls = False
    el.m_panelRootWindow = MagicMock()
    el._update_backend_indicator = MagicMock()
    el.get_document_model = MagicMock(return_value=MagicMock())
    el.send_listener = MagicMock()
    el._doc_type_label = "writer"
    selector = MagicMock()
    flags = sidebar_mode_flags_for_doc_type("writer")

    def get_optional(_root, name):
        if name == "chat_mode_selector":
            return selector
        return None

    with patch("plugin.chatbot.config_ui_helpers.populate_combobox_with_lru"), patch("plugin.chatbot.panel_factory.get_text_model", return_value="m"), patch(
        "plugin.chatbot.panel_factory.get_config", return_value=""
    ), patch(
        "plugin.chatbot.panel_factory.get_current_endpoint", return_value=""
    ), patch(
        "plugin.chatbot.panel_factory.get_optional_control",
        side_effect=get_optional,
    ), patch(
        "plugin.chatbot.chat_sidebar_mode.mode_from_selector_with_flags",
        return_value=CHAT_MODE_LIBRARIAN,
    ) as read_mode, patch(
        "plugin.chatbot.chat_sidebar_mode.populate_mode_selector_with_flags",
    ) as populate, patch(
        "plugin.chatbot.chat_sidebar_mode.set_selector_mode_with_flags",
    ) as restore:
        order: list[str] = []
        read_mode.side_effect = lambda *_args, **_kwargs: order.append("read") or CHAT_MODE_LIBRARIAN
        populate.side_effect = lambda *_args, **_kwargs: order.append("populate")
        restore.side_effect = lambda *_args, **_kwargs: order.append("restore")
        el._refresh_controls_from_config()

    assert order == ["read", "populate", "restore"]
    restore.assert_called_once_with(selector, CHAT_MODE_LIBRARIAN, flags)


def test_chat_mode_listener_ignores_refresh():
    from unittest.mock import MagicMock

    from plugin.chatbot.chat_sidebar_mode import SidebarModeFlags

    el = _thin_panel_element()
    el.ctx = MagicMock()
    el._in_refresh_controls = True
    el._apply_sidebar_mode = MagicMock()
    selector = MagicMock()
    selector.getSelectedItemPos.return_value = 0
    selector.getText.return_value = "Chat"
    selector.addItemListener = MagicMock()
    send = MagicMock()
    send.sidebar_state.send.is_busy = False
    flags = SidebarModeFlags()
    el._wire_chat_mode_listener(selector, MagicMock(), send, None, flags)
    listener = selector.addItemListener.call_args[0][0]
    listener.on_item_state_changed(None)
    el._apply_sidebar_mode.assert_not_called()

    el._in_refresh_controls = False
    listener.on_item_state_changed(None)
    el._apply_sidebar_mode.assert_called_once()


def _wire_buttons_setup(**extra_controls):
    from unittest.mock import MagicMock

    el = _thin_panel_element()
    el.ctx = MagicMock()
    el.xFrame = MagicMock()
    el.session = MagicMock()
    el.frame_session = None
    el._live_panel_uid = "uid"
    el._apply_sidebar_mode = MagicMock()
    send = MagicMock()
    stop = MagicMock()
    controls = {
        "send": send,
        "stop": stop,
        "query": MagicMock(),
        "response": MagicMock(),
        "image_model_selector": None,
        "model_selector": None,
        "status": None,
        "chat_mode_selector": None,
        "aspect_ratio_selector": None,
        "base_size_input": None,
        "clear": None,
        "chk_voice": None,
        "btn_settings": None,
        "btn_python": None,
        "btn_latex": None,
        "btn_search": None,
        "btn_hamburger": None,
        **extra_controls,
    }
    return el, controls, send, stop


import contextlib


@contextlib.contextmanager
def _wire_buttons_patches(send_listener=None, *, send_patch=None, doc_type_patch=None, ext_url=""):
    from unittest.mock import MagicMock, patch

    with contextlib.ExitStack() as stack:
        stack.enter_context(patch("plugin.chatbot.chat_sidebar_mode.greeting_for_sidebar_mode", return_value=""))
        stack.enter_context(patch("plugin.chatbot.panel_factory.header_third_button_kind", return_value=""))
        stack.enter_context(patch("plugin.chatbot.panel_factory.get_extension_url", return_value=ext_url))
        stack.enter_context(patch("plugin.chatbot.panel_factory.menu_icon_filename", return_value="python_16.png"))
        ctor = stack.enter_context(
            send_patch if send_patch is not None else patch("plugin.chatbot.panel.SendButtonListener", return_value=send_listener)
        )
        mock_reg_debug = stack.enter_context(patch("plugin.chatbot.panel_factory.register_debug_live_panel"))
        mock_reg_live = stack.enter_context(patch("plugin.doc.live_panels.register_live_panel"))
        stack.enter_context(
            doc_type_patch if doc_type_patch is not None else patch("plugin.framework.doc_type.get_document_type", return_value=MagicMock())
        )
        stack.enter_context(patch("plugin.framework.doc_type.doc_type_label_for_enum", return_value="writer"))
        stack.enter_context(patch("plugin.framework.doc_type.doc_type_title_for_label", return_value="Writer"))
        stack.enter_context(patch("plugin.framework.doc_type.get_document_uno_services", return_value=frozenset()))
        stack.enter_context(patch("plugin.chatbot.panel_factory.start_watchdog_thread"))
        stack.enter_context(patch("plugin.chatbot.panel.StopButtonListener", return_value=MagicMock()))
        mock_release = stack.enter_context(patch("plugin.chatbot.panel_factory.release_live_sidebar"))
        yield ctor, mock_release, mock_reg_debug, mock_reg_live


def test_wire_buttons_missing_mode_flags_still_attaches_send_and_stop() -> None:
    """None mode_flags must not AttributeError inside the Send/Stop try."""
    from unittest.mock import MagicMock

    el, controls, send, stop = _wire_buttons_setup(chat_mode_selector=MagicMock())
    sentinel = MagicMock(name="send_listener")

    with _wire_buttons_patches(send_listener=sentinel):
        el._wire_buttons(controls, MagicMock(), "chat", None)

    send.addActionListener.assert_called_once_with(sentinel)
    stop.addActionListener.assert_called_once()
    el._apply_sidebar_mode.assert_called_once()


def test_settings_and_search_icons_match_menubar_hamburger_and_header() -> None:
    from unittest.mock import MagicMock, patch

    from plugin.chatbot.hamburger_menu import show_hamburger_menu
    from plugin.framework.menu_icon_dpi import STOCK_ICON_MATH, STOCK_ICON_SEARCH, STOCK_ICON_SETTINGS
    from plugin.menu_state import MenuIcons

    def _fake_graphic(_ctx: object, icon: str) -> MagicMock:
        graphic = MagicMock()
        graphic.source = icon
        return graphic

    img_mgr = MagicMock()
    img_mgr.hasImage.return_value = False
    smgr = MagicMock()
    smgr.createInstanceWithContext.return_value.getUIConfigurationManager.return_value.getImageManager.return_value = img_mgr
    with (
        patch("plugin.menu_state.get_ctx", return_value=MagicMock()),
        patch("plugin.menu_state.get_service_manager", return_value=smgr),
        patch("plugin.menu_state.load_menu_graphic", side_effect=_fake_graphic),
        patch("plugin.framework.menu_icon_dpi.resolve_menu_icon_pixel_size", return_value=16),
        patch("plugin.framework.appearance.get_style_window", return_value=None),
        patch("plugin.app.get_menu_icon", return_value=None),
    ):
        MenuIcons().apply()
    menubar = {c.args[1][0]: c.args[2][0].source for c in img_mgr.insertImages.call_args_list if c.args[0] == 0}

    popup = MagicMock()
    popup.execute.return_value = 0
    hb_ctx = MagicMock()
    hb_ctx.getServiceManager.return_value.createInstanceWithContext.return_value = popup
    with (
        patch("plugin.chatbot.hamburger_menu.is_writer", return_value=True),
        patch("plugin.chatbot.hamburger_menu.is_calc", return_value=False),
        patch("plugin.chatbot.hamburger_menu.is_draw", return_value=False),
        patch("plugin.chatbot.hamburger_menu.load_menu_graphic", side_effect=_fake_graphic),
    ):
        show_hamburger_menu(hb_ctx, MagicMock(), MagicMock())
    id_to_cmd = {c.args[0]: c.args[1] for c in popup.setCommand.call_args_list}
    hamburger = {id_to_cmd[c.args[0]]: c.args[1].source for c in popup.setItemImage.call_args_list}

    el, controls, _send, _stop = _wire_buttons_setup(chat_mode_selector=MagicMock())
    for btn_id in ("btn_settings", "btn_python", "btn_search"):
        ctrl = MagicMock()
        ctrl.getModel.return_value = MagicMock()
        controls[btn_id] = ctrl

    with _wire_buttons_patches(send_listener=MagicMock(), ext_url="file:///ext"):
        el._wire_buttons(controls, MagicMock(), "chat", None)

    settings_cmd = "org.extension.writeragent:main.settings"
    search_cmd = "org.extension.writeragent:embeddings.search_dialog"
    latex_cmd = "org.extension.writeragent:writer.insert_latex_dialog"

    assert menubar[settings_cmd] == hamburger[settings_cmd] == controls["btn_settings"].getModel.return_value.ImageURL == STOCK_ICON_SETTINGS
    assert menubar[search_cmd] == hamburger[search_cmd] == controls["btn_search"].getModel.return_value.ImageURL == STOCK_ICON_SEARCH
    assert menubar[latex_cmd] == hamburger[latex_cmd] == STOCK_ICON_MATH
    assert controls["btn_python"].getModel.return_value.ImageURL == "file:///ext/assets/python_16.png"


def test_wire_buttons_sets_stock_play_icon_on_voice_checkbox() -> None:
    """chk_voice uses the stock play graphic, keeps its XDL empty label, and sets a peer accessible name."""
    from pathlib import Path
    from unittest.mock import MagicMock, patch
    import xml.etree.ElementTree as ET

    from plugin.framework.menu_icon_dpi import STOCK_ICON_PLAY

    chk_voice = MagicMock()
    chk_model = MagicMock(Label="from-xdl")
    chk_voice.getModel.return_value = chk_model
    el, controls, _send, _stop = _wire_buttons_setup(
        chat_mode_selector=MagicMock(),
        chk_voice=chk_voice,
    )

    with (
        _wire_buttons_patches(send_listener=MagicMock(), ext_url=""),
        patch("plugin.chatbot.panel_factory.get_config", return_value=False),
    ):
        el._wire_buttons(controls, MagicMock(), "chat", None)

    assert chk_model.Label == "from-xdl"
    assert chk_model.ImageURL == STOCK_ICON_PLAY
    assert chk_model.HelpText == "Speak responses aloud (TTS)"
    chk_voice.getPeer.return_value.setProperty.assert_any_call("AccessibleName", "Speak responses aloud (TTS)")

    root = Path(__file__).resolve().parents[2]
    # Repo: extension/Dialogs/; make release bundle: Dialogs/ at OXT root.
    xdl_path = next(
        (
            candidate
            for candidate in (
                root / "extension" / "Dialogs" / "ChatPanelDialog.xdl",
                root / "Dialogs" / "ChatPanelDialog.xdl",
            )
            if candidate.is_file()
        ),
        None,
    )
    assert xdl_path is not None, "ChatPanelDialog.xdl not found"
    dlg_ns = "{http://openoffice.org/2000/dialog}"
    chk_elem = ET.parse(xdl_path).getroot().find(f".//{dlg_ns}checkbox[@{dlg_ns}id='chk_voice']")
    assert chk_elem is not None
    assert chk_elem.attrib.get(f"{dlg_ns}value") == ""


def test_setup_sessions_save_as_existing_target_preserves_destination_chat(tmp_path):
    """Save As over an existing file with its own history must not overwrite that history."""
    import hashlib

    from plugin.chatbot.history_db import get_chat_history

    old_url = "file:///tmp/source.odt"
    new_url = "file:///tmp/target.odt"
    old_id = hashlib.sha256(old_url.encode("utf-8")).hexdigest()
    new_id = hashlib.sha256(new_url.encode("utf-8")).hexdigest()
    props = {"WriterAgentSessionID": old_id, "WriterAgentSessionURL": old_url}
    db_path = str(tmp_path / "writeragent_history.db")

    # Source chat
    get_chat_history(old_id, db_path).add_message("user", "source chat")
    # Pre-existing target chat
    get_chat_history(new_id, db_path).add_message("user", "pre-existing target chat")

    history = _save_as_sessions(tmp_path, props, new_url)

    # The source chat must stay intact
    assert history(old_id, db_path).get_messages()[0]["content"] == "source chat"
    # The target chat must not be overwritten by the source chat
    assert history(new_id, db_path).get_messages()[0]["content"] == "pre-existing target chat"
    assert len(history(new_id, db_path).get_messages()) == 1


def test_get_real_interface_failure_retry_and_disposing() -> None:
    """A retry after getRealInterface failure must reset _released so disposing runs cleanup."""
    from unittest.mock import MagicMock, patch

    from plugin.framework.errors import UnoObjectError

    el = _thin_panel_element()
    el.ctx = MagicMock()
    el.xParentWindow = MagicMock()
    el.ResourceURL = "private:resource/ChatPanel"
    el._released = False
    frame_session = MagicMock()
    el.frame_session = frame_session
    panel = MagicMock()

    attempts = 0

    def fake_wire(*_args: object, **_kwargs: object) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("first build fails")

    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
        patch("plugin.chatbot.panel_factory.initialize_extension_paths"),
        patch("plugin.chatbot.panel_factory.apply_deck_icons"),
        patch.object(el, "_getOrCreatePanelRootWindow", return_value=MagicMock()),
        patch("plugin.chatbot.panel_factory.ChatToolPanel", return_value=panel),
        patch("plugin.chatbot.panel_factory.wire_chatpanel_controls", side_effect=fake_wire),
    ):
        with pytest.raises(UnoObjectError):
            el.getRealInterface()
        assert el._released is True
        assert el.toolpanel is None
        frame_session.release_panel.assert_called_once()
        frame_session.release_panel.reset_mock()

        # Retry must reset _released to False and succeed
        result = el.getRealInterface()
        assert result is panel
        assert el._released is False

    # Disposing must perform cleanup and release frame session
    with (
        patch("plugin.framework.event_bus.get_event_bus"),
        patch("plugin.doc.live_panels.unregister_live_panel") as unreg_mock,
    ):
        el._live_panel_uid = "doc-uid-1"
        el.disposing()
        assert el._released is True
        frame_session.release_panel.assert_called_once()
        unreg_mock.assert_called_once_with("doc-uid-1", el)
        frame_session.release_panel.reset_mock()
        unreg_mock.reset_mock()

        # Second disposing call short-circuits due to _released latch
        el.disposing()
        frame_session.release_panel.assert_not_called()
        unreg_mock.assert_not_called()


def test_chat_mode_listener_reverts_selector_when_busy() -> None:
    """Selecting a new mode while busy must revert the combo box to the active mode without desync."""
    from unittest.mock import MagicMock, patch

    from plugin.chatbot.chat_sidebar_mode import SidebarModeFlags

    el = _thin_panel_element()
    el.ctx = MagicMock()
    el.doc_session = MagicMock(name="doc_session")
    el.web_session = MagicMock(name="web_session")
    el.librarian_session = MagicMock(name="librarian_session")
    el.session = el.doc_session
    el._current_mode = "chat"
    el._apply_sidebar_mode = MagicMock()

    selector = MagicMock()
    send_listener = MagicMock()
    send_listener.sidebar_state.send.is_busy = True
    mode_flags = SidebarModeFlags()

    with (
        patch("plugin.chatbot.chat_sidebar_mode.greeting_for_sidebar_mode", return_value=""),
        patch("plugin.chatbot.chat_sidebar_mode.mode_from_selector_with_flags", return_value="web"),
        patch("plugin.chatbot.chat_sidebar_mode.set_selector_mode_with_flags") as revert_mock,
    ):
            el._wire_chat_mode_listener(
                selector, MagicMock(), send_listener, MagicMock(), mode_flags
            )
            mode_listener = selector.addItemListener.call_args[0][0]

            # When busy: item state changed must revert selector to current applied mode ("chat")
            mode_listener.on_item_state_changed(MagicMock())
            revert_mock.assert_called_once_with(selector, "chat", mode_flags)
            el._apply_sidebar_mode.assert_not_called()

            # When not busy: item state changed applies the new mode
            send_listener.sidebar_state.send.is_busy = False
            mode_listener.on_item_state_changed(MagicMock())
            el._apply_sidebar_mode.assert_called_once()
            assert el._apply_sidebar_mode.call_args[0][0] == "web"


def test_queued_config_refresh_after_disposing_noops() -> None:
    """A config refresh callback queued before teardown must no-op after disposal."""
    from unittest.mock import MagicMock, patch

    el = _thin_panel_element()
    el.ctx = MagicMock()
    root = MagicMock()
    root.getControl.side_effect = AssertionError("getControl must not be called after disposal")
    el.m_panelRootWindow = root
    el.send_listener = None
    el.frame_session = None

    with (
        patch("plugin.framework.event_bus.get_event_bus"),
        patch("plugin.doc.live_panels.unregister_live_panel"),
    ):
        el.disposing()
    assert el._released is True

    # Calling refresh directly (as if dequeued from main thread or via config:changed) must return early without touching controls
    el._refresh_controls_from_config()
    el._refresh_controls_from_config(key="text_model")  # root.getControl raises if touched


def test_wire_buttons_doc_type_probe_failure_stores_unknown() -> None:
    """If get_document_type raises before storing a label, cached_doc_type must be unknown."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    el, controls, send, stop = _wire_buttons_setup()
    el._doc_type_label = "unknown"
    el._doc_type_title = "Unknown"
    el._doc_uno_services = frozenset()
    sentinel = SimpleNamespace(
        cached_doc_type=None,
        initial_doc_type=None,
        cached_uno_services=None,
        sidebar_mode_flags=None,
        _set_button_states=MagicMock(),
    )

    with _wire_buttons_patches(
        send_listener=sentinel,
        doc_type_patch=patch("plugin.framework.doc_type.get_document_type", side_effect=RuntimeError("probe failed")),
    ):
        mode_flags = el._sidebar_mode_flags()
        el._wire_buttons(controls, MagicMock(), "chat", mode_flags)

    send.addActionListener.assert_called_once_with(sentinel)
    stop.addActionListener.assert_called_once()
    assert sentinel.cached_doc_type == "unknown"
    assert sentinel.initial_doc_type == "Unknown"
    assert sentinel.cached_uno_services == frozenset()


def test_setup_sessions_session_id_write_failure_keeps_old_id(tmp_path):
    import hashlib
    from unittest.mock import MagicMock, patch

    from plugin.chatbot.history_db import get_chat_history

    old_url = "file:///tmp/original.odt"
    new_url = "file:///tmp/copy.odt"
    old_id = hashlib.sha256(old_url.encode("utf-8")).hexdigest()
    props = {
        "WriterAgentSessionID": old_id,
        "WriterAgentSessionURL": old_url,
    }

    el = _thin_panel_element()
    el.ctx = object()
    model = MagicMock()
    model.getURL.return_value = new_url
    db_path = str(tmp_path / "writeragent_history.db")

    def _get(_model, name, default=None):
        return props.get(name, default)

    def _set(_model, name, value):
        if name == "WriterAgentSessionID":
            raise RuntimeError("id write failed")
        props[name] = value

    def _history(session_id, path=None):
        return get_chat_history(session_id, db_path)

    with (
        patch("plugin.chatbot.panel_factory.get_chat_system_prompt_for_document", return_value="SEEDED"),
        patch("plugin.chatbot.panel_factory.get_document_property", side_effect=_get),
        patch("plugin.chatbot.panel_factory.set_document_property", side_effect=_set),
        patch("plugin.chatbot.history_db.get_chat_history", side_effect=_history),
        patch("plugin.chatbot.chat_session.ChatSession") as mock_chat_session,
    ):
        el._setup_sessions(model, "")

    assert props["WriterAgentSessionID"] == old_id
    assert props["WriterAgentSessionURL"] == old_url
    assert mock_chat_session.call_args_list[0].kwargs["session_id"] == old_id


def test_setup_sessions_session_url_write_failure_keeps_new_id(tmp_path):
    import hashlib
    from unittest.mock import MagicMock, patch

    from plugin.chatbot.history_db import get_chat_history

    old_url = "file:///tmp/original.odt"
    new_url = "file:///tmp/copy.odt"
    old_id = hashlib.sha256(old_url.encode("utf-8")).hexdigest()
    new_id = hashlib.sha256(new_url.encode("utf-8")).hexdigest()
    props = {
        "WriterAgentSessionID": old_id,
        "WriterAgentSessionURL": old_url,
    }

    el = _thin_panel_element()
    el.ctx = object()
    model = MagicMock()
    model.getURL.return_value = new_url
    db_path = str(tmp_path / "writeragent_history.db")

    def _get(_model, name, default=None):
        return props.get(name, default)

    def _failing_set(_model, name, value):
        if name == "WriterAgentSessionURL":
            raise RuntimeError("url write failed")
        props[name] = value

    def _successful_set(_model, name, value):
        props[name] = value

    def _history(session_id, path=None):
        return get_chat_history(session_id, db_path)

    with (
        patch("plugin.chatbot.panel_factory.get_chat_system_prompt_for_document", return_value="SEEDED"),
        patch("plugin.chatbot.panel_factory.get_document_property", side_effect=_get),
        patch("plugin.chatbot.panel_factory.set_document_property", side_effect=_failing_set),
        patch("plugin.chatbot.history_db.get_chat_history", side_effect=_history),
        patch("plugin.chatbot.chat_session.ChatSession") as mock_chat_session,
    ):
        el._setup_sessions(model, "")

    assert props["WriterAgentSessionID"] == new_id
    assert props["WriterAgentSessionURL"] == old_url
    assert mock_chat_session.call_args_list[0].kwargs["session_id"] == new_id

    # Call _setup_sessions again with a setter that writes every property.
    # After the second call, WriterAgentSessionURL is the new URL and
    # WriterAgentSessionID is unchanged. That locks the fork_to == session_id self-heal.
    mock_chat_session.reset_mock()
    with (
        patch("plugin.chatbot.panel_factory.get_chat_system_prompt_for_document", return_value="SEEDED"),
        patch("plugin.chatbot.panel_factory.get_document_property", side_effect=_get),
        patch("plugin.chatbot.panel_factory.set_document_property", side_effect=_successful_set),
        patch("plugin.chatbot.history_db.get_chat_history", side_effect=_history),
        patch("plugin.chatbot.chat_session.ChatSession") as mock_chat_session,
    ):
        el._setup_sessions(model, "")

    assert props["WriterAgentSessionURL"] == new_url
    assert props["WriterAgentSessionID"] == new_id


class _DirtyingChatDoc:
    """Document whose session-property writes mark it modified."""

    def __init__(self, *, url: str = "", modified: bool = False) -> None:
        self.url = url
        self._modified = modified
        self.props: dict[str, str] = {}

    def getURL(self) -> str:
        return self.url

    def isModified(self) -> bool:
        return self._modified

    def setModified(self, modified: bool) -> None:
        self._modified = bool(modified)

    def addDocumentEventListener(self, listener: object) -> None:
        return None

    def removeDocumentEventListener(self, listener: object) -> None:
        return None


def _setup_sessions_on_dirtying_doc(doc: _DirtyingChatDoc) -> None:
    from unittest.mock import MagicMock, patch

    el = _thin_panel_element()
    el.ctx = object()

    def _get(_model, name, default=None):
        return doc.props.get(name, default)

    def _set(_model, name, value):
        doc.props[name] = str(value)
        doc.setModified(True)
        return True

    with (
        patch("plugin.chatbot.panel_factory.get_chat_system_prompt_for_document", return_value="SEEDED"),
        patch("plugin.chatbot.panel_factory.get_document_property", side_effect=_get),
        patch("plugin.chatbot.panel_factory.set_document_property", side_effect=_set),
        patch("plugin.chatbot.chat_session.ChatSession", return_value=MagicMock()),
    ):
        el._setup_sessions(doc, "")


def test_setup_sessions_leaves_a_clean_document_unmodified() -> None:
    doc = _DirtyingChatDoc()
    _setup_sessions_on_dirtying_doc(doc)
    assert "WriterAgentSessionID" in doc.props
    assert doc.isModified() is False


def test_setup_sessions_stamps_url_without_dirtying_a_clean_saved_document() -> None:
    doc = _DirtyingChatDoc(url="file:///tmp/saved.odt")
    doc.props["WriterAgentSessionID"] = "already-saved-id"
    _setup_sessions_on_dirtying_doc(doc)
    assert doc.props["WriterAgentSessionURL"] == "file:///tmp/saved.odt"
    assert doc.isModified() is False


def test_setup_sessions_keeps_an_already_modified_document_modified() -> None:
    doc = _DirtyingChatDoc(modified=True)
    _setup_sessions_on_dirtying_doc(doc)
    assert "WriterAgentSessionID" in doc.props
    assert doc.isModified() is True


def test_setup_sessions_forks_a_copied_file_without_dirtying_a_clean_document() -> None:
    """A copied file restamps id and URL without leaving a clean document modified."""
    import hashlib
    from unittest.mock import patch

    old_url = "file:///tmp/original.odt"
    new_url = "file:///tmp/copy.odt"
    old_id = hashlib.sha256(old_url.encode("utf-8")).hexdigest()
    new_id = hashlib.sha256(new_url.encode("utf-8")).hexdigest()
    doc = _DirtyingChatDoc(url=new_url)
    doc.props["WriterAgentSessionID"] = old_id
    doc.props["WriterAgentSessionURL"] = old_url
    with patch("plugin.chatbot.history_db.fork_doc_chat_history"):
        _setup_sessions_on_dirtying_doc(doc)
    assert doc.props["WriterAgentSessionID"] == new_id
    assert doc.props["WriterAgentSessionURL"] == new_url
    assert doc.isModified() is False


def test_get_real_interface_second_queued_create_keeps_first_panel():
    from unittest.mock import MagicMock, patch

    el = _thin_panel_element()
    el.ctx = MagicMock()
    el.xParentWindow = MagicMock()
    el.ResourceURL = "private:resource/ChatPanel"
    root = MagicMock()
    panel = MagicMock()

    def run_twice(fn, *args, **kwargs):
        fn(*args, **kwargs)
        fn(*args, **kwargs)

    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=run_twice),
        patch("plugin.chatbot.panel_factory.initialize_extension_paths"),
        patch("plugin.chatbot.panel_factory.apply_deck_icons"),
        patch.object(el, "_getOrCreatePanelRootWindow", return_value=root),
        patch("plugin.chatbot.panel_factory.ChatToolPanel", return_value=panel) as mock_panel,
        patch("plugin.chatbot.panel_factory.wire_chatpanel_controls") as mock_wire,
    ):
        result = el.getRealInterface()

    mock_panel.assert_called_once()
    mock_wire.assert_called_once()
    assert result is panel
    assert el.toolpanel is panel


def test_wire_buttons_send_constructor_failure_clears_stale_listener():
    from unittest.mock import MagicMock, patch
    from plugin.chatbot.chat_sidebar_mode import SidebarModeFlags

    el, controls, send, _stop = _wire_buttons_setup()
    el.send_listener = MagicMock(name="stale_send_listener")

    with (
        _wire_buttons_patches(send_patch=patch("plugin.chatbot.panel.SendButtonListener", side_effect=RuntimeError("constructor fail"))),
        pytest.raises(RuntimeError, match="constructor fail"),
    ):
        el._wire_buttons(controls, MagicMock(), "chat", SidebarModeFlags())

    assert el.send_listener is None
    send.addActionListener.assert_not_called()


def test_initialize_extension_paths_logging_failure_does_not_escape():
    from unittest.mock import MagicMock, patch
    from plugin.chatbot import panel_factory as pf

    pf._paths_initialized = False
    try:
        mock_init_logging = MagicMock(side_effect=RuntimeError("logging fail"))
        with (
            patch("plugin.framework.queue_executor.main.is_current", return_value=False),
            patch(
                "plugin.framework.queue_executor.main.call",
                side_effect=lambda fn, *args, timeout=None, bound_scope=None, **kwargs: fn(*args, **kwargs),
            ),
            patch.object(pf, "get_extension_path", return_value="/tmp/ext"),
            patch.object(pf, "init_logging", mock_init_logging),
            patch("plugin.writer.locale.ai_grammar_proofreader.ensure_writeragent_proofreader_configured"),
        ):
            pf.initialize_extension_paths(object())
        assert pf._paths_initialized is False
        mock_init_logging.assert_called()
    finally:
        pf._paths_initialized = False


def test_initialize_extension_paths_handler_still_inits_logging():
    from unittest.mock import MagicMock, patch
    from plugin.chatbot import panel_factory as pf

    pf._paths_initialized = False
    try:
        mock_init_logging = MagicMock()
        with (
            patch("plugin.framework.queue_executor.main.is_current", return_value=False),
            patch(
                "plugin.framework.queue_executor.main.call",
                side_effect=lambda fn, *args, timeout=None, bound_scope=None, **kwargs: fn(*args, **kwargs),
            ),
            patch.object(pf, "get_extension_path", side_effect=RuntimeError("path fail")),
            patch.object(pf, "init_logging", mock_init_logging),
        ):
            pf.initialize_extension_paths(object())
        assert pf._paths_initialized is False
        mock_init_logging.assert_called_once()
    finally:
        pf._paths_initialized = False


def test_plan_session_id_all_eight_cases() -> None:
    import hashlib
    from plugin.chatbot.panel_factory import SessionIdPlan, plan_session_id

    fixed_uuid = "11111111-2222-3333-4444-555555555555"
    url1 = "file:///tmp/doc1.odt"
    hash1 = hashlib.sha256(url1.encode("utf-8")).hexdigest()
    url2 = "file:///tmp/doc2.odt"
    hash2 = hashlib.sha256(url2.encode("utf-8")).hexdigest()

    # 1. no id, url non-empty
    p1 = plan_session_id(None, None, url1, fixed_uuid)
    assert p1 == SessionIdPlan(session_id=hash1, fork_from=None, stamp_url=True)

    # 2. no id, no url
    p2 = plan_session_id(None, None, "", fixed_uuid)
    assert p2 == SessionIdPlan(session_id=fixed_uuid, fork_from=None, stamp_url=False)

    # 3. stored url non-empty and differs from url, and sha256(url) != stored_id
    p3 = plan_session_id("stored_id_x", url1, url2, fixed_uuid)
    assert p3 == SessionIdPlan(session_id=hash2, fork_from="stored_id_x", stamp_url=True)

    # 4. no stored url, url non-empty, stored id is 64-char lowercase hex, differs from sha256(url)
    p4 = plan_session_id(hash1, None, url2, fixed_uuid)
    assert p4 == SessionIdPlan(session_id=hash2, fork_from=hash1, stamp_url=True)

    # 5. hash equals stored id -> fork_from=None, session_id=stored_id, stamp_url=True when url non-empty
    p5a = plan_session_id(hash2, url1, url2, fixed_uuid)
    assert p5a == SessionIdPlan(session_id=hash2, fork_from=None, stamp_url=True)
    p5b = plan_session_id(hash1, None, url1, fixed_uuid)
    assert p5b == SessionIdPlan(session_id=hash1, fork_from=None, stamp_url=True)

    # 6. stored id is not a sha256 hex (UUID), no stored url, url non-empty -> no fork, stamp_url=True
    p6 = plan_session_id("some-uuid-string", None, url1, fixed_uuid)
    assert p6 == SessionIdPlan(session_id="some-uuid-string", fork_from=None, stamp_url=True)

    # 7. stored url equals url -> no fork, stamp_url=False
    p7 = plan_session_id("any_id", url1, url1, fixed_uuid)
    assert p7 == SessionIdPlan(session_id="any_id", fork_from=None, stamp_url=False)

    # 8. stored id set, url empty -> no fork, stamp_url=False
    p8 = plan_session_id("any_id", url1, "", fixed_uuid)
    assert p8 == SessionIdPlan(session_id="any_id", fork_from=None, stamp_url=False)


class _SaveEvent:
    def __init__(self, name: str, source: object) -> None:
        self.EventName = name
        self.Source = source
        self.ViewController = None
        self.Supplement = None


class _SessionChatDoc:
    """Minimal document for Save / Save As session tests."""

    def __init__(self, url: str = "") -> None:
        self.url = url
        self.props: dict[str, str] = {}
        self._modified = False
        self.listeners: list[object] = []

    def getURL(self) -> str:
        return self.url

    def isModified(self) -> bool:
        return self._modified

    def setModified(self, modified: bool) -> None:
        self._modified = bool(modified)

    def addDocumentEventListener(self, listener: object) -> None:
        self.listeners.append(listener)

    def removeDocumentEventListener(self, listener: object) -> None:
        self.listeners.remove(listener)


class _SaveSendListener:
    """Send listener stub for Save As rebind tests."""

    def __init__(self, session: object, *, busy: bool = False) -> None:
        from types import SimpleNamespace

        self.session = session
        self.sidebar_state = SimpleNamespace(send=SimpleNamespace(is_busy=busy))
        self.clear_listener = None
        self._turn = None
        self._orphan_send_outcome = None
        self.stop_requested = False

    def set_session(self, session: object) -> None:
        self.session = session

    def render_session_messages(self, session: object, greeting: object = None) -> None:
        return None


def _history_patches(tmp_path, doc: _SessionChatDoc):
    from plugin.chatbot.history_db import get_chat_history

    db_path = str(tmp_path / "writeragent_history.db")
    props = doc.props

    def _get(_model, name, default=None):
        return props.get(name, default)

    def _set(_model, name, value):
        props[name] = value
        doc.setModified(True)
        return True

    def _history(session_id, path=None):
        return get_chat_history(session_id, db_path)

    return db_path, _get, _set, _history


def _session_save_patches(tmp_path, doc: _SessionChatDoc):
    from unittest.mock import patch

    _db_path, _get, _set, _history = _history_patches(tmp_path, doc)
    return (
        patch("plugin.chatbot.panel_factory.get_chat_system_prompt_for_document", return_value="SEEDED"),
        patch("plugin.chatbot.panel_factory.get_document_property", side_effect=_get),
        patch("plugin.chatbot.panel_factory.set_document_property", side_effect=_set),
        patch("plugin.chatbot.history_db.get_chat_history", side_effect=_history),
        patch("plugin.chatbot.chat_session.get_chat_history", side_effect=_history),
        patch("plugin.chatbot.chat_session.ChatSession.refresh_document_context"),
    )


def test_save_as_done_stamps_url_after_untitled_save(tmp_path) -> None:
    """Untitled Save As stamps WriterAgentSessionURL in memory so a later copy can fork."""
    import hashlib

    doc = _SessionChatDoc()
    props = doc.props
    el = _thin_panel_element()
    el.ctx = object()
    with _nested_patches(_session_save_patches(tmp_path, doc)):
        el._setup_sessions(doc, "")
        untitled_id = props["WriterAgentSessionID"]
        assert len(untitled_id) == 64
        assert "WriterAgentSessionURL" not in props
        new_url = "file:///tmp/first-save.odt"
        doc.url = new_url
        listener = doc.listeners[0]
        listener.documentEventOccured(_SaveEvent("OnSaveAsDone", doc))
        url_id = hashlib.sha256(new_url.encode("utf-8")).hexdigest()
        assert props["WriterAgentSessionID"] == url_id
        assert props["WriterAgentSessionURL"] == new_url
        assert doc.isModified() is False
        listener.documentEventOccured(_SaveEvent("OnUnload", doc))
    assert doc.listeners == []


def test_onsave_stamps_url_when_id_has_no_stored_url(tmp_path) -> None:
    """OnSave writes WriterAgentSessionURL when the document has an id and no stored URL."""
    doc = _SessionChatDoc(url="file:///tmp/saved.odt")
    props = doc.props
    props["WriterAgentSessionID"] = "a" * 64
    el = _thin_panel_element()
    el.ctx = object()
    with _nested_patches(_session_save_patches(tmp_path, doc)):
        el._setup_sessions(doc, "")
        del props["WriterAgentSessionURL"]
        listener = doc.listeners[0]
        listener.documentEventOccured(_SaveEvent("OnSave", doc))
        assert props["WriterAgentSessionURL"] == "file:///tmp/saved.odt"
        listener.documentEventOccured(_SaveEvent("OnUnload", doc))
    assert doc.listeners == []


def test_save_as_done_rebinds_open_panel_history(tmp_path) -> None:
    """Save As while the sidebar is open writes later messages to the new file's session."""
    import hashlib

    from plugin.chatbot.history_db import get_chat_history

    old_url = "file:///tmp/contract_a.odt"
    new_url = "file:///tmp/contract_b.odt"
    old_id = hashlib.sha256(old_url.encode("utf-8")).hexdigest()
    new_id = hashlib.sha256(new_url.encode("utf-8")).hexdigest()
    doc = _SessionChatDoc(url=old_url)
    props = doc.props
    props["WriterAgentSessionID"] = old_id
    props["WriterAgentSessionURL"] = old_url
    el = _thin_panel_element()
    el.ctx = object()
    db_path, _get, _set, _history = _history_patches(tmp_path, doc)
    with _nested_patches(_session_save_patches(tmp_path, doc)):
        el._setup_sessions(doc, "")
        el.doc_session.add_user_message("before save as")
        doc.url = new_url
        listener = doc.listeners[0]
        listener.documentEventOccured(_SaveEvent("OnSaveAsDone", doc))
        assert props["WriterAgentSessionID"] == new_id
        assert props["WriterAgentSessionURL"] == new_url
        assert el.doc_session.session_id == new_id
        el.doc_session.add_user_message("after save as")
        listener.documentEventOccured(_SaveEvent("OnUnload", doc))

    old_msgs = [msg.get("content") for msg in get_chat_history(old_id, db_path).get_messages()]
    new_msgs = [msg.get("content") for msg in get_chat_history(new_id, db_path).get_messages()]
    assert "before save as" in old_msgs
    assert "after save as" not in old_msgs
    assert "before save as" in new_msgs
    assert "after save as" in new_msgs


def test_save_as_during_live_turn_keeps_reply_on_new_id(tmp_path) -> None:
    """Save As during a live reply leaves the turn alive and stores the answer under the new id."""
    import hashlib

    from plugin.chatbot.history_db import get_chat_history
    from plugin.chatbot.tool_loop_actions import begin_send_turn, persist_assistant_on_turn

    old_url = "file:///tmp/contract_a.odt"
    new_url = "file:///tmp/contract_b.odt"
    old_id = hashlib.sha256(old_url.encode("utf-8")).hexdigest()
    new_id = hashlib.sha256(new_url.encode("utf-8")).hexdigest()
    doc = _SessionChatDoc(url=old_url)
    props = doc.props
    props["WriterAgentSessionID"] = old_id
    props["WriterAgentSessionURL"] = old_url
    el = _thin_panel_element()
    el.ctx = object()
    db_path, _get, _set, _history = _history_patches(tmp_path, doc)
    with _nested_patches(_session_save_patches(tmp_path, doc)):
        el._setup_sessions(doc, "")
        send = _SaveSendListener(el.doc_session, busy=True)
        el.send_listener = send
        el.session = el.doc_session
        turn = begin_send_turn(send)
        el.doc_session.add_user_message("review clause 4")
        doc.url = new_url
        listener = doc.listeners[0]
        listener.documentEventOccured(_SaveEvent("OnSaveAsDone", doc))
        assert turn.alive is True
        persist_assistant_on_turn(send, content="Clause 4 is risky because X.")
        listener.documentEventOccured(_SaveEvent("OnUnload", doc))

    new_msgs = [msg.get("content") for msg in get_chat_history(new_id, db_path).get_messages()]
    old_msgs = [msg.get("content") for msg in get_chat_history(old_id, db_path).get_messages()]
    assert "Clause 4 is risky because X." in new_msgs
    assert "Clause 4 is risky because X." not in old_msgs


def test_save_as_idle_keeps_tool_rows_notice_and_web_session(tmp_path) -> None:
    """Idle Save As keeps tool rows, an unsaved conversation, and writes web history to the new id."""
    import hashlib

    from plugin.chatbot.chat_session import append_slash_local_message, history_save_failed_text
    from plugin.chatbot.history_db import get_chat_history

    old_url = "file:///tmp/contract_a.odt"
    new_url = "file:///tmp/contract_b.odt"
    old_id = hashlib.sha256(old_url.encode("utf-8")).hexdigest()
    new_id = hashlib.sha256(new_url.encode("utf-8")).hexdigest()
    doc = _SessionChatDoc(url=old_url)
    props = doc.props
    props["WriterAgentSessionID"] = old_id
    props["WriterAgentSessionURL"] = old_url
    el = _thin_panel_element()
    el.ctx = object()
    db_path, _get, _set, _history = _history_patches(tmp_path, doc)
    with _nested_patches(_session_save_patches(tmp_path, doc)):
        el._setup_sessions(doc, "")
        el.doc_session.add_user_message("q")
        el.doc_session.add_assistant_message(tool_calls=[{"id": "1", "function": {"name": "get", "arguments": "{}"}}])
        el.doc_session.add_tool_result("1", "R")
        el.doc_session.add_assistant_message("ans")
        append_slash_local_message(el.doc_session, "/help text")
        before = [(msg.get("role"), msg.get("content")) for msg in el.doc_session.messages]
        doc.url = new_url
        listener = doc.listeners[0]
        listener.documentEventOccured(_SaveEvent("OnSaveAsDone", doc))
        after = [(msg.get("role"), msg.get("content")) for msg in el.doc_session.messages]
        assert after == before
        el.web_session.add_user_message("web after save as")

        failed_old_url = "file:///tmp/failed_a.odt"
        failed_new_url = "file:///tmp/failed_b.odt"
        failed_old_id = hashlib.sha256(failed_old_url.encode("utf-8")).hexdigest()
        failed = _SessionChatDoc(url=failed_old_url)
        failed.props["WriterAgentSessionID"] = failed_old_id
        failed.props["WriterAgentSessionURL"] = failed_old_url
        failed_el = _thin_panel_element()
        failed_el.ctx = object()
        failed_patches = _session_save_patches(tmp_path, failed)
        with _nested_patches(failed_patches):
            failed_el._setup_sessions(failed, "")
            failed_el.doc_session._dropped_db = failed_el.doc_session.db
            failed_el.doc_session.db = None
            failed_el.doc_session.add_user_message("unsaved q")
            failed_el.doc_session.add_assistant_message("unsaved a")
            failed_el.doc_session.history_notice = history_save_failed_text()
            failed.url = failed_new_url
            failed.listeners[0].documentEventOccured(_SaveEvent("OnSaveAsDone", failed))
            assert [msg.get("content") for msg in failed_el.doc_session.messages if msg.get("role") != "system"] == [
                "unsaved q",
                "unsaved a",
            ]
            assert failed_el.doc_session.history_notice == history_save_failed_text()
            failed.listeners[0].documentEventOccured(_SaveEvent("OnUnload", failed))
        listener.documentEventOccured(_SaveEvent("OnUnload", doc))

    web_msgs = [msg.get("content") for msg in get_chat_history(new_id + "_web", db_path).get_messages()]
    assert "web after save as" in web_msgs


def test_save_as_over_existing_chat_waits_until_idle(tmp_path) -> None:
    """Save As over a file with its own chat shows that chat when idle, and waits while a send is busy."""
    import hashlib

    from plugin.chatbot.history_db import get_chat_history

    old_url = "file:///tmp/source.odt"
    new_url = "file:///tmp/target.odt"
    old_id = hashlib.sha256(old_url.encode("utf-8")).hexdigest()
    new_id = hashlib.sha256(new_url.encode("utf-8")).hexdigest()
    db_path = str(tmp_path / "writeragent_history.db")
    get_chat_history(new_id, db_path).add_message("user", "target chat")

    idle_doc = _SessionChatDoc(url=old_url)
    idle_doc.props["WriterAgentSessionID"] = old_id
    idle_doc.props["WriterAgentSessionURL"] = old_url
    idle_el = _thin_panel_element()
    idle_el.ctx = object()
    idle_el._current_mode = "chat"
    with _nested_patches(_session_save_patches(tmp_path, idle_doc)):
        idle_el._setup_sessions(idle_doc, "")
        idle_el.doc_session.add_user_message("source chat")
        idle_send = _SaveSendListener(idle_el.doc_session, busy=False)
        idle_el.send_listener = idle_send
        idle_el.session = idle_el.doc_session
        idle_doc.url = new_url
        idle_doc.listeners[0].documentEventOccured(_SaveEvent("OnSaveAsDone", idle_doc))
        assert idle_el.doc_session.session_id == new_id
        assert any(msg.get("content") == "target chat" for msg in idle_el.doc_session.messages)
        idle_doc.listeners[0].documentEventOccured(_SaveEvent("OnUnload", idle_doc))

    busy_doc = _SessionChatDoc(url=old_url)
    busy_doc.props["WriterAgentSessionID"] = old_id
    busy_doc.props["WriterAgentSessionURL"] = old_url
    busy_el = _thin_panel_element()
    busy_el.ctx = object()
    busy_el._current_mode = "chat"
    with _nested_patches(_session_save_patches(tmp_path, busy_doc)):
        busy_el._setup_sessions(busy_doc, "")
        busy_el.doc_session.add_user_message("source chat")
        busy_send = _SaveSendListener(busy_el.doc_session, busy=True)
        busy_el.send_listener = busy_send
        busy_el.session = busy_el.doc_session
        busy_doc.url = new_url
        busy_doc.listeners[0].documentEventOccured(_SaveEvent("OnSaveAsDone", busy_doc))
        assert busy_el.doc_session.session_id == old_id
        assert any(msg.get("content") == "source chat" for msg in busy_el.doc_session.messages)
        busy_send.sidebar_state.send.is_busy = False
        busy_doc.listeners[0].documentEventOccured(_SaveEvent("OnSave", busy_doc))
        assert busy_el.doc_session.session_id == new_id
        assert any(msg.get("content") == "target chat" for msg in busy_el.doc_session.messages)
        busy_doc.listeners[0].documentEventOccured(_SaveEvent("OnUnload", busy_doc))


def _non_system_contents(session: object) -> list[object]:
    return [msg.get("content") for msg in session.messages if msg.get("role") != "system"]


def test_clear_after_save_as_stays_cleared_on_reopen(tmp_path) -> None:
    """Clear after Save As must stay gone when the file is reopened from its on-disk id."""
    import hashlib

    untitled = _SessionChatDoc()
    untitled_el = _thin_panel_element()
    untitled_el.ctx = object()
    with _nested_patches(_session_save_patches(tmp_path, untitled)):
        untitled_el._setup_sessions(untitled, "")
        untitled_el.doc_session.add_user_message("secret")
        disk = dict(untitled.props)
        untitled.url = "file:///tmp/untitled-saved.odt"
        untitled.listeners[0].documentEventOccured(_SaveEvent("OnSaveAsDone", untitled))
        untitled_el.doc_session.clear()
        untitled.listeners[0].documentEventOccured(_SaveEvent("OnUnload", untitled))

    reopened_untitled = _SessionChatDoc("file:///tmp/untitled-saved.odt")
    reopened_untitled.props.update(disk)
    reopened_untitled_el = _thin_panel_element()
    reopened_untitled_el.ctx = object()
    with _nested_patches(_session_save_patches(tmp_path, reopened_untitled)):
        reopened_untitled_el._setup_sessions(reopened_untitled, "")
        assert "secret" not in _non_system_contents(reopened_untitled_el.doc_session)
        reopened_untitled.listeners[0].documentEventOccured(_SaveEvent("OnUnload", reopened_untitled))

    old_url = "file:///tmp/contract_a.odt"
    new_url = "file:///tmp/contract_b.odt"
    old_id = hashlib.sha256(old_url.encode("utf-8")).hexdigest()
    saved = _SessionChatDoc(url=old_url)
    saved.props["WriterAgentSessionID"] = old_id
    saved.props["WriterAgentSessionURL"] = old_url
    saved_el = _thin_panel_element()
    saved_el.ctx = object()
    with _nested_patches(_session_save_patches(tmp_path, saved)):
        saved_el._setup_sessions(saved, "")
        saved_el.doc_session.add_user_message("secret")
        disk = dict(saved.props)
        saved.url = new_url
        saved.listeners[0].documentEventOccured(_SaveEvent("OnSaveAsDone", saved))
        saved_el.doc_session.clear()
        saved.listeners[0].documentEventOccured(_SaveEvent("OnUnload", saved))

    reopened_saved = _SessionChatDoc(new_url)
    reopened_saved.props.update(disk)
    reopened_saved_el = _thin_panel_element()
    reopened_saved_el.ctx = object()
    with _nested_patches(_session_save_patches(tmp_path, reopened_saved)):
        reopened_saved_el._setup_sessions(reopened_saved, "")
        assert "secret" not in _non_system_contents(reopened_saved_el.doc_session)
        reopened_saved.listeners[0].documentEventOccured(_SaveEvent("OnUnload", reopened_saved))


def test_reopen_copy_does_not_take_later_source_chat(tmp_path) -> None:
    """A copy made before any chat must not pick up messages typed later in the source."""
    import hashlib

    old_url = "file:///tmp/empty_a.odt"
    new_url = "file:///tmp/empty_b.odt"
    old_id = hashlib.sha256(old_url.encode("utf-8")).hexdigest()
    source = _SessionChatDoc(url=old_url)
    source.props["WriterAgentSessionID"] = old_id
    source.props["WriterAgentSessionURL"] = old_url
    source_el = _thin_panel_element()
    source_el.ctx = object()
    with _nested_patches(_session_save_patches(tmp_path, source)):
        source_el._setup_sessions(source, "")
        disk = dict(source.props)
        source.url = new_url
        source.listeners[0].documentEventOccured(_SaveEvent("OnSaveAsDone", source))
        source.listeners[0].documentEventOccured(_SaveEvent("OnUnload", source))

    later = _SessionChatDoc(url=old_url)
    later.props["WriterAgentSessionID"] = old_id
    later.props["WriterAgentSessionURL"] = old_url
    later_el = _thin_panel_element()
    later_el.ctx = object()
    with _nested_patches(_session_save_patches(tmp_path, later)):
        later_el._setup_sessions(later, "")
        later_el.doc_session.add_user_message("typed later in A")
        later.listeners[0].documentEventOccured(_SaveEvent("OnUnload", later))

    reopened = _SessionChatDoc(new_url)
    reopened.props.update(disk)
    reopened_el = _thin_panel_element()
    reopened_el.ctx = object()
    with _nested_patches(_session_save_patches(tmp_path, reopened)):
        reopened_el._setup_sessions(reopened, "")
        assert "typed later in A" not in _non_system_contents(reopened_el.doc_session)
        reopened.listeners[0].documentEventOccured(_SaveEvent("OnUnload", reopened))


def test_save_as_over_cleared_copy_carries_source_chat(tmp_path) -> None:
    """Save As from A over a cleared B that was already copied from A must carry A's chat."""
    import hashlib

    from plugin.chatbot.history_db import get_chat_history

    old_url = "file:///tmp/source_a.odt"
    new_url = "file:///tmp/cleared_b.odt"
    old_id = hashlib.sha256(old_url.encode("utf-8")).hexdigest()
    new_id = hashlib.sha256(new_url.encode("utf-8")).hexdigest()
    first = _SessionChatDoc(url=old_url)
    first.props["WriterAgentSessionID"] = old_id
    first.props["WriterAgentSessionURL"] = old_url
    first_el = _thin_panel_element()
    first_el.ctx = object()
    db_path, _get, _set, _history = _history_patches(tmp_path, first)
    with _nested_patches(_session_save_patches(tmp_path, first)):
        first_el._setup_sessions(first, "")
        first_el.doc_session.add_user_message("A chat")
        first.url = new_url
        first.listeners[0].documentEventOccured(_SaveEvent("OnSaveAsDone", first))
        first_el.doc_session.clear()
        first.listeners[0].documentEventOccured(_SaveEvent("OnUnload", first))

    again = _SessionChatDoc(url=old_url)
    again.props["WriterAgentSessionID"] = old_id
    again.props["WriterAgentSessionURL"] = old_url
    again_el = _thin_panel_element()
    again_el.ctx = object()
    with _nested_patches(_session_save_patches(tmp_path, again)):
        again_el._setup_sessions(again, "")
        again.url = new_url
        again.listeners[0].documentEventOccured(_SaveEvent("OnSaveAsDone", again))
        assert "A chat" in _non_system_contents(again_el.doc_session)
        again.listeners[0].documentEventOccured(_SaveEvent("OnUnload", again))

    new_msgs = [msg.get("content") for msg in get_chat_history(new_id, db_path).get_messages()]
    assert "A chat" in new_msgs


def test_save_as_over_web_only_target_keeps_live_chat_reply(tmp_path) -> None:
    """Save As over a web-only target keeps a live Chat reply and shows the target's web chat."""
    import hashlib

    from plugin.chatbot.history_db import get_chat_history
    from plugin.chatbot.tool_loop_actions import begin_send_turn, persist_assistant_on_turn

    old_url = "file:///tmp/web_source.odt"
    new_url = "file:///tmp/web_target.odt"
    old_id = hashlib.sha256(old_url.encode("utf-8")).hexdigest()
    new_id = hashlib.sha256(new_url.encode("utf-8")).hexdigest()
    db_path = str(tmp_path / "writeragent_history.db")
    get_chat_history(new_id + "_web", db_path).add_message("user", "B web")

    doc = _SessionChatDoc(url=old_url)
    doc.props["WriterAgentSessionID"] = old_id
    doc.props["WriterAgentSessionURL"] = old_url
    el = _thin_panel_element()
    el.ctx = object()
    el._current_mode = "chat"
    with _nested_patches(_session_save_patches(tmp_path, doc)):
        el._setup_sessions(doc, "")
        el.doc_session.add_user_message("question")
        el.doc_session.add_assistant_message(tool_calls=[{"id": "1", "function": {"name": "get", "arguments": "{}"}}])
        el.doc_session.add_tool_result("1", "TOOL ROW")
        el.web_session.add_user_message("A web")
        send = _SaveSendListener(el.doc_session, busy=True)
        el.send_listener = send
        el.session = el.doc_session
        turn = begin_send_turn(send)
        doc.url = new_url
        doc.listeners[0].documentEventOccured(_SaveEvent("OnSaveAsDone", doc))
        assert turn.alive is True
        assert el.doc_session.session_id == new_id
        assert "question" in _non_system_contents(el.doc_session)
        assert any(msg.get("content") == "TOOL ROW" for msg in el.doc_session.messages)
        persist_assistant_on_turn(send, content="reply")
        assert "B web" in _non_system_contents(el.web_session)
        assert "A web" not in _non_system_contents(el.web_session)
        doc.listeners[0].documentEventOccured(_SaveEvent("OnUnload", doc))

    chat_msgs = [msg.get("content") for msg in get_chat_history(new_id, db_path).get_messages()]
    web_msgs = [msg.get("content") for msg in get_chat_history(new_id + "_web", db_path).get_messages()]
    assert "question" in chat_msgs
    assert "reply" in chat_msgs
    assert "B web" in web_msgs
    assert "A web" not in web_msgs


def test_save_as_url_write_failure_keeps_in_memory_rows(tmp_path) -> None:
    """A URL write failure after a successful copy must keep the live transcript."""
    import hashlib
    from unittest.mock import patch

    old_url = "file:///tmp/url_fail_a.odt"
    new_url = "file:///tmp/url_fail_b.odt"
    old_id = hashlib.sha256(old_url.encode("utf-8")).hexdigest()
    doc = _SessionChatDoc(url=old_url)
    doc.props["WriterAgentSessionID"] = old_id
    doc.props["WriterAgentSessionURL"] = old_url
    el = _thin_panel_element()
    el.ctx = object()
    _db_path, _get, _set, _history = _history_patches(tmp_path, doc)

    def _failing_url_set(_model, name, value):
        if name == "WriterAgentSessionURL":
            raise RuntimeError("url write failed")
        return _set(_model, name, value)

    patches = (
        patch("plugin.chatbot.panel_factory.get_chat_system_prompt_for_document", return_value="SEEDED"),
        patch("plugin.chatbot.panel_factory.get_document_property", side_effect=_get),
        patch("plugin.chatbot.panel_factory.set_document_property", side_effect=_failing_url_set),
        patch("plugin.chatbot.history_db.get_chat_history", side_effect=_history),
        patch("plugin.chatbot.chat_session.get_chat_history", side_effect=_history),
        patch("plugin.chatbot.chat_session.ChatSession.refresh_document_context"),
    )
    with _nested_patches(patches):
        el._setup_sessions(doc, "")
        el.doc_session.add_user_message("q")
        el.doc_session.add_assistant_message(tool_calls=[{"id": "1", "function": {"name": "get", "arguments": "{}"}}])
        el.doc_session.add_tool_result("1", "TOOL ROW")
        doc.url = new_url
        doc.listeners[0].documentEventOccured(_SaveEvent("OnSaveAsDone", doc))
        assert "q" in _non_system_contents(el.doc_session)
        assert any(msg.get("content") == "TOOL ROW" for msg in el.doc_session.messages)
        doc.listeners[0].documentEventOccured(_SaveEvent("OnUnload", doc))


def _nested_patches(patches):
    from contextlib import ExitStack

    stack = ExitStack()
    for item in patches:
        stack.enter_context(item)
    return stack


def test_debug_live_panels_registry_and_iter() -> None:
    import gc
    from unittest.mock import patch
    from plugin.chatbot.panel_factory import (
        _LIVE_CHAT_PANELS,
        iter_debug_live_chat_panels,
        register_debug_live_panel,
        unregister_debug_live_panel,
    )

    class _Dummy:
        pass

    obj = _Dummy()
    register_debug_live_panel(obj)
    assert obj in _LIVE_CHAT_PANELS

    with patch("plugin.chatbot.panel_factory.debug_env_active", return_value=False):
        assert iter_debug_live_chat_panels() == []
        assert obj in _LIVE_CHAT_PANELS

    with patch("plugin.chatbot.panel_factory.debug_env_active", return_value=True):
        assert obj in iter_debug_live_chat_panels()

    unregister_debug_live_panel(obj)
    assert obj not in _LIVE_CHAT_PANELS

    # Weakref collection
    obj2 = _Dummy()
    register_debug_live_panel(obj2)
    assert obj2 in _LIVE_CHAT_PANELS
    del obj2
    gc.collect()
    with patch("plugin.chatbot.panel_factory.debug_env_active", return_value=True):
        assert iter_debug_live_chat_panels() == []


def test_wire_buttons_send_add_action_listener_failure_disposes_and_reraises() -> None:
    from unittest.mock import MagicMock
    from plugin.chatbot.chat_sidebar_mode import SidebarModeFlags

    el, controls, send, stop = _wire_buttons_setup()
    send.addActionListener.side_effect = RuntimeError("send attach failed")
    sentinel = MagicMock(name="send_listener")

    with _wire_buttons_patches(send_listener=sentinel) as (_ctor, mock_release, _mock_reg_debug, mock_reg_live):
        with pytest.raises(RuntimeError, match="send attach failed"):
            el._wire_buttons(controls, MagicMock(), "chat", SidebarModeFlags())

    sentinel.disposing.assert_called_once_with(None)
    mock_release.assert_called_once_with(el)
    assert el.send_listener is None
    mock_reg_live.assert_not_called()

    # A subsequent wire_buttons succeeds and attaches Stop
    send.addActionListener.side_effect = None
    with _wire_buttons_patches(send_listener=sentinel):
        ret = el._wire_buttons(controls, MagicMock(), "chat", SidebarModeFlags())

    assert ret is sentinel
    stop.addActionListener.assert_called_once()


def test_wire_buttons_stop_failure_aborts_registration() -> None:
    from unittest.mock import MagicMock
    from plugin.chatbot.chat_sidebar_mode import SidebarModeFlags

    el, controls, _send, stop = _wire_buttons_setup()
    stop.addActionListener.side_effect = RuntimeError("stop attach failed")
    sentinel = MagicMock(name="send_listener")

    with _wire_buttons_patches(send_listener=sentinel) as (ctor, mock_release, mock_reg_debug, mock_reg_live):
        with pytest.raises(RuntimeError, match="stop attach failed"):
            el._wire_buttons(controls, MagicMock(), "chat", SidebarModeFlags())

    assert "sidebar_include_brainstorming" not in ctor.call_args.kwargs
    sentinel.disposing.assert_called_once_with(None)
    mock_release.assert_called_once_with(el)
    assert el.send_listener is None
    mock_reg_live.assert_not_called()
    mock_reg_debug.assert_not_called()


def test_chat_panel_element_disposing_removes_both_listeners() -> None:
    from unittest.mock import MagicMock

    el = _thin_panel_element()
    root = MagicMock()
    el.m_panelRootWindow = root
    tp = MagicMock()
    rl = MagicMock()
    tp.resize_listener = rl
    el.toolpanel = tp
    rich_l = MagicMock()
    el._rich_control_listener = rich_l

    el.disposing()
    assert root.removeWindowListener.call_count == 2
    root.removeWindowListener.assert_any_call(rl)
    root.removeWindowListener.assert_any_call(rich_l)
    assert el._rich_control_listener is None
    assert tp.resize_listener is None

    # Without rich listener, only resize listener is removed
    root.reset_mock()
    tp.resize_listener = rl
    el._rich_control_listener = None
    el.disposing()
    root.removeWindowListener.assert_called_once_with(rl)


def test_refresh_controls_populates_model_combos_without_readding_listeners() -> None:
    from unittest.mock import MagicMock, patch

    el = _thin_panel_element()
    el.ctx = MagicMock()
    el.m_panelRootWindow = MagicMock()
    el.send_listener = MagicMock()
    el._doc_type_label = "writer"

    model_sel = MagicMock()
    image_sel = MagicMock()
    controls = {"model_selector": model_sel, "image_model_selector": image_sel}
    el.m_panelRootWindow.getControl.side_effect = lambda n: controls.get(n)

    with (
        patch("plugin.chatbot.panel_factory.get_optional_control", side_effect=lambda _r, n: controls.get(n)),
        patch("plugin.chatbot.config_ui_helpers.populate_combobox_with_lru", return_value="gpt-4o") as mock_pop,
        patch("plugin.chatbot.panel_factory.set_text_model"),
        patch("plugin.chatbot.panel_factory.set_image_model"),
        patch("plugin.chatbot.panel_factory.memo_text_models_or_fetch", return_value=None),
        patch("plugin.chatbot.panel_factory.memo_image_models_or_fetch", return_value=None),
    ):
        el._wire_model_selectors(controls)
        assert model_sel.addItemListener.call_count == 1
        assert image_sel.addItemListener.call_count == 1
        assert [call.args[0] for call in mock_pop.call_args_list] == [model_sel, image_sel]

        # Now config refresh: should populate again, but not add listeners
        el._refresh_controls_from_config()
        assert model_sel.addItemListener.call_count == 1
        assert image_sel.addItemListener.call_count == 1
        assert [call.args[0] for call in mock_pop.call_args_list] == [model_sel, image_sel] * 2


def test_refresh_controls_mode_selector_caching() -> None:
    from unittest.mock import MagicMock, patch

    el = _thin_panel_element()
    el.ctx = MagicMock()
    el.m_panelRootWindow = MagicMock()
    el.send_listener = MagicMock()
    el._doc_type_label = "writer"

    chat_mode = MagicMock()
    chat_mode.getSelectedItemPos.return_value = 1
    controls = {"chat_mode_selector": chat_mode}
    el.m_panelRootWindow.getControl.side_effect = lambda n: controls.get(n)

    with (
        patch("plugin.chatbot.panel_factory.get_optional_control", side_effect=lambda _r, n: controls.get(n)),
        patch("plugin.chatbot.panel_factory.ChatPanelElement._populate_model_combos"),
        patch("plugin.chatbot.panel_factory.ChatPanelElement._update_backend_indicator"),
        patch("plugin.chatbot.chat_sidebar_mode.populate_mode_selector_with_flags") as mock_pop_mode,
        patch("plugin.chatbot.chat_sidebar_mode.mode_from_selector_with_flags", return_value="web"),
        patch("plugin.chatbot.chat_sidebar_mode.set_selector_mode_with_flags"),
    ):
        # First refresh: labels change from None -> ("Chat", "Web", ...) -> populate runs
        el._refresh_controls_from_config()
        assert mock_pop_mode.call_count == 1

        # Second refresh: same doc type ("writer"), same labels -> populate skipped
        el._refresh_controls_from_config()
        assert mock_pop_mode.call_count == 1

        # Third refresh: doc type changes -> labels differ -> populate runs again
        el._doc_type_label = "calc"
        el._refresh_controls_from_config()
        assert mock_pop_mode.call_count == 2


def test_sidebar_reasoning_effort_wires_and_refreshes() -> None:
    from unittest.mock import MagicMock, patch

    el = _thin_panel_element()
    el.ctx = MagicMock()
    el.m_panelRootWindow = MagicMock()
    el.send_listener = MagicMock()
    el._doc_type_label = "writer"

    effort_sel = MagicMock()
    controls = {"reasoning_effort_selector": effort_sel}
    el.m_panelRootWindow.getControl.side_effect = lambda n: controls.get(n)

    with (
        patch("plugin.chatbot.panel_factory.get_optional_control", side_effect=lambda _r, n: controls.get(n)),
        patch("plugin.chatbot.config_ui_helpers.populate_reasoning_effort_selector") as mock_pop_effort,
        patch("plugin.chatbot.panel_factory.ChatPanelElement._populate_model_combos"),
        patch("plugin.chatbot.panel_factory.ChatPanelElement._update_backend_indicator"),
    ):
        el._wire_model_selectors(controls)
        assert effort_sel.addItemListener.call_count == 1
        assert mock_pop_effort.call_count == 1

        # Now config refresh: populates again, but does not re-add listener
        el._refresh_controls_from_config()
        assert effort_sel.addItemListener.call_count == 1
        assert mock_pop_effort.call_count == 2


def test_close_hook_prevents_double_release():
    from unittest.mock import MagicMock, patch
    from plugin.framework.frame_session import FrameSession
    from plugin.chatbot.panel_factory import ChatPanelElement, _bind_close_hook

    with patch("plugin.chatbot.panel_factory.release_live_sidebar") as mock_release:
        ctx = MagicMock()
        frame = MagicMock()
        parent = MagicMock()
        session = FrameSession(frame)

        panel = ChatPanelElement(ctx, frame, parent, "url", session)
        session.bind_panel(panel)
        listener = MagicMock()
        query = MagicMock()

        _bind_close_hook(session, panel, listener, query)

        session.dispose()
        mock_release.assert_called_once_with(panel, query)
        assert session.panel is None

        mock_release.reset_mock()
        session.dispose()
        mock_release.assert_not_called()


def test_release_live_sidebar_called_twice_is_noop():
    from unittest.mock import MagicMock
    from plugin.chatbot.panel_factory import release_live_sidebar

    panel = MagicMock()
    panel._live_panel_uid = "doc1"
    panel._released = False
    panel.frame_session = MagicMock()
    listener = MagicMock()
    panel.send_listener = listener

    release_live_sidebar(panel, None)
    listener.disposing.assert_called_once_with(None)
    panel.frame_session.release_panel.assert_called_once_with(panel, None)

    release_live_sidebar(panel, None)
    # A second release (frame close hook, then element dispose) must not raise.
    # It now short-circuits due to the _released flag.
    assert listener.disposing.call_count == 1
    assert panel.frame_session.release_panel.call_count == 1


def test_rebound_panel_does_not_accumulate_close_hooks():
    from unittest.mock import MagicMock
    from plugin.framework.frame_session import FrameSession
    from plugin.chatbot.panel_factory import ChatPanelElement, _bind_close_hook, release_live_sidebar

    ctx = MagicMock()
    frame = MagicMock()
    parent = MagicMock()
    session = FrameSession(frame)

    panel1 = ChatPanelElement(ctx, frame, parent, "url", session)
    session.bind_panel(panel1)
    _bind_close_hook(session, panel1, MagicMock(), MagicMock())
    assert len(session._close_hooks) == 1

    # Close panel 1 (sidebar closed / mode switched)
    release_live_sidebar(panel1)
    assert len(session._close_hooks) == 0

    # Panel 2 created on reopened deck for same frame
    panel2 = ChatPanelElement(ctx, frame, parent, "url", session)
    session.bind_panel(panel2)
    _bind_close_hook(session, panel2, MagicMock(), MagicMock())
    assert len(session._close_hooks) == 1


def test_session_id_stability():
    import hashlib

    from plugin.chatbot.panel_factory import ChatPanelElement
    from plugin.framework.errors import WriterAgentException

    class _MockPropertySet:
        def __init__(self):
            self.properties = {}

        def getPropertySetInfo(self):
            class _MockInfo:
                def __init__(self, props):
                    self.props = props

                def hasPropertyByName(self, name):
                    return name in self.props

            return _MockInfo(self.properties)

        def hasByName(self, name):
            return name in self.properties

        def getPropertyValue(self, name):
            if name in self.properties:
                return self.properties[name]
            raise WriterAgentException("UnknownPropertyException")

        def addProperty(self, name, attributes, default_value):
            self.properties[name] = default_value

        def setPropertyValue(self, name, value):
            if name not in self.properties:
                raise WriterAgentException("UnknownPropertyException")
            self.properties[name] = value

        def removeProperty(self, name):
            if name in self.properties:
                del self.properties[name]

    class _MockDocumentModel:
        def __init__(self, url="file:///mock/test.odt"):
            self.url = url
            self.props = _MockPropertySet()

        def getURL(self):
            return self.url

        def getDocumentProperties(self):
            class _MockDocProps:
                def __init__(self, props):
                    self.UserDefinedProperties = props

            return _MockDocProps(self.props)

        def getPropertySetInfo(self):
            return self.props.getPropertySetInfo()

        def supportsService(self, service_name):
            return service_name == "com.sun.star.text.TextDocument"

        def isModified(self):
            return False

        def setModified(self, modified):
            return None

        def addDocumentEventListener(self, listener):
            self._session_listener = listener

        def removeDocumentEventListener(self, listener):
            self._session_listener = None

    class _MockCtx:
        def getValueByName(self, name):
            return None

    panel = ChatPanelElement(_MockCtx(), None, None, "test_url")
    model = _MockDocumentModel("file:///test/my_doc.odt")

    # 1. First run: Should generate a stable ID based on URL (hash) since no property exists
    panel._setup_sessions(model, "some instructions")
    assert panel.session is not None
    first_session_id = panel.session.session_id

    assert first_session_id is not None
    assert first_session_id == hashlib.sha256(b"file:///test/my_doc.odt").hexdigest()

    # Verify the property was stored back onto the document model
    stored_id = model.props.properties.get("WriterAgentSessionID")
    assert stored_id == first_session_id

    # 2. Simulate "save as" to a new URL, but keeping properties intact
    model.url = "file:///test/renamed.odt"
    panel._setup_sessions(model, "different instructions")

    # It should regenerate the ID to isolate the copied document, but fork the history
    assert panel.session is not None
    second_session_id = panel.session.session_id
    assert second_session_id != first_session_id
    assert second_session_id == hashlib.sha256(b"file:///test/renamed.odt").hexdigest()

    # 3. Simulate new unsaved document with no URL and no properties
    unsaved_model = _MockDocumentModel("")
    panel._setup_sessions(unsaved_model, "")

    assert panel.session is not None
    third_session_id = panel.session.session_id
    assert third_session_id is not None
    assert len(third_session_id) > 10

    stored_id_3 = unsaved_model.props.properties.get("WriterAgentSessionID")
    assert stored_id_3 == third_session_id


def _make_combo_ctrl(initial_text: str = ""):
    class _Combo:
        def __init__(self, text: str) -> None:
            self.text = text
            self.items: list[str] = []
            self.selection = None

        def getText(self) -> str:
            return self.text

        def setText(self, text: str) -> None:
            self.text = text

        def getItemCount(self) -> int:
            return len(self.items)

        def removeItems(self, pos: int, count: int) -> None:
            del self.items[pos : pos + count]

        def addItems(self, items, _pos: int) -> None:
            self.items.extend(items)

        def setSelection(self, sel) -> None:
            self.selection = sel

    return _Combo(initial_text)


def test_sidebar_refresh_keeps_uncommitted_typed_text_and_follows_external_changes():
    from unittest.mock import MagicMock, patch
    from plugin.framework.config import save

    endpoint = "https://openrouter.ai/api"
    save({"endpoint": endpoint, "text_model": "openai/gpt-oss-20b", "image_model": "google/gemini-2.5-flash-image"})
    save({"api_keys_by_endpoint": {endpoint: "sk-or-test"}})

    el = _thin_panel_element()
    text_ctrl = _make_combo_ctrl()
    image_ctrl = _make_combo_ctrl()
    root = MagicMock()
    root.getControl.side_effect = lambda name: {"model_selector": text_ctrl, "image_model_selector": image_ctrl}.get(name)
    el.m_panelRootWindow = root

    with (
        patch("plugin.chatbot.panel_factory.memo_text_models_or_fetch", return_value=["openai/gpt-oss-20b", "anthropic/claude-sonnet-4"]),
        patch("plugin.chatbot.panel_factory.memo_image_models_or_fetch", return_value=["google/gemini-2.5-flash-image", "openai/gpt-image-1"]),
    ):
        el._populate_model_combos(text_ctrl, image_ctrl)
        assert text_ctrl.text == "openai/gpt-oss-20b"
        assert image_ctrl.text == "google/gemini-2.5-flash-image"

        # 1. User types partial model ids; config:changed refresh preserves typed text and items update.
        text_ctrl.setText("anthro")
        text_ctrl.setSelection((6, 6))
        image_ctrl.setText("gpt-img")
        image_ctrl.setSelection((7, 7))
        el._populate_model_combos(text_ctrl, image_ctrl)
        assert text_ctrl.text == "anthro"
        assert text_ctrl.selection == (6, 6)
        assert "anthropic/claude-sonnet-4" in text_ctrl.items
        assert image_ctrl.text == "gpt-img"
        assert image_ctrl.selection == (7, 7)

        # 2. Edited box whose text equals the newly stored value is set normally, not kept as uncommitted.
        text_ctrl.setText("anthropic/claude-sonnet-4")
        save({"text_model": "anthropic/claude-sonnet-4"})
        el._populate_model_combos(text_ctrl, image_ctrl)
        assert el._painted_models["model_lru"] == (endpoint, "anthropic/claude-sonnet-4")

        # 3. Unedited text follows an external model change.
        save({"text_model": "openai/gpt-oss-20b"})
        el._populate_model_combos(text_ctrl, image_ctrl)
        assert text_ctrl.text == "openai/gpt-oss-20b"

        # 4. Endpoint change resets even if the box had typed text.
        text_ctrl.setText("half-typed")
        save({"endpoint": "https://api.openai.com/v1", "text_model": "gpt-4o"})
        el._populate_model_combos(text_ctrl, image_ctrl)
        assert text_ctrl.text != "half-typed"


def test_on_keystore_unlocked_posts_refresh_unless_released():
    from unittest.mock import patch

    el = _thin_panel_element()
    posted: list[tuple[object, object]] = []
    with patch("plugin.chatbot.panel_factory.main.post", side_effect=lambda fn, **kw: posted.append((fn, kw))):
        el._on_keystore_unlocked()
        assert len(posted) == 1
        assert posted[0][0] == el._refresh_controls_from_config
        assert posted[0][1] == {"bound_scope": None}

        el._released = True
        el._on_keystore_unlocked()
        assert len(posted) == 1


def test_create_ui_element_refusals_raise_the_declared_exceptions():
    from com.sun.star.container import NoSuchElementException
    from com.sun.star.lang import IllegalArgumentException
    from plugin.chatbot.panel_factory import ChatPanelFactory

    factory = ChatPanelFactory(None)
    with pytest.raises(NoSuchElementException) as unknown:
        factory.createUIElement("private:resource/toolpanel/Other", ())
    assert unknown.value.Context is factory

    with pytest.raises(IllegalArgumentException) as no_parent:
        factory.createUIElement("private:resource/toolpanel/ChatPanel", ())
    assert no_parent.value.Context is factory
    assert no_parent.value.ArgumentPosition == 1
