import os
import sys

# Ensure this worktree root takes precedence over editable installs in .venv
_repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _repo_root not in sys.path:
    sys.path.insert(0, _repo_root)

# Layer A thread guard defaults on in non-release bundles; keep headless pytest stable.
os.environ.setdefault("WRITERAGENT_UNO_THREAD_GUARD", "0")
# Disable OS keystore in pytest so existing tests keep plain-text JSON behavior.
os.environ["WRITERAGENT_KEYSTORE"] = "0"
import contextlib
import gc
import socketserver
import types
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from tests.harness.strip_bundle import asserts_stripped, requires_asserts  # noqa: F401

# shutdown() waits out the serve_forever poll, so the stdlib's 0.5 s default costs every test
# with an HTTP server half a second.
socketserver.BaseServer.serve_forever.__defaults__ = (0.01,)


_GC_POLICY_INSTALL_MODULES = frozenset(
    {
        "tests.framework.test_gc_policy",
    }
)


@pytest.fixture
def gc_policy_restored():
    """Restore gc_policy module state and gc.callbacks after gc_policy unit tests."""
    import gc as gc_mod

    from plugin.framework import gc_policy

    was_enabled = gc_mod.isenabled()
    callbacks = list(gc_mod.callbacks)
    thresholds = gc_mod.get_threshold()
    main_ident = gc_policy._main_ident
    posted_at = gc_policy._posted_at
    last_full = gc_policy._last_full
    off_main_count = gc_policy._off_main_count
    off_main_samples = list(gc_policy._off_main_samples)
    refused = gc_policy._refused
    reenabled = gc_policy._reenabled
    pl_key = "pythonloader"
    had_pythonloader = pl_key in sys.modules
    saved_pythonloader = sys.modules.get(pl_key)
    if not had_pythonloader:
        sys.modules[pl_key] = types.ModuleType(pl_key)
    gc_mod.enable()
    try:
        yield
    finally:
        gc_policy._main_ident = main_ident
        gc_policy._posted_at = posted_at
        gc_policy._last_full = last_full
        gc_policy._off_main_count = off_main_count
        gc_policy._off_main_samples[:] = off_main_samples
        gc_policy._refused = refused
        gc_policy._reenabled = reenabled
        if had_pythonloader:
            if saved_pythonloader is not None:
                sys.modules[pl_key] = saved_pythonloader
        else:
            sys.modules.pop(pl_key, None)
        gc_mod.callbacks[:] = callbacks
        gc_mod.set_threshold(*thresholds)
        if was_enabled:
            gc_mod.enable()
        else:
            gc_mod.disable()


@contextlib.contextmanager
def restored_manifest():
    """Save and restore ``plugin.framework.config_schema`` manifest globals around a block."""
    from plugin.framework import config_schema as schema

    orig = (
        schema.MODULES,
        schema.CONFIG_DEFAULTS,
        schema.CONFIG_SCHEMAS,
        schema.FLAT_TO_MODULE_KEY,
        schema.SECRET_CONFIG_KEYS,
        schema.SECRET_ENTRY_FIELDS,
    )
    try:
        yield schema
    finally:
        (
            schema.MODULES,
            schema.CONFIG_DEFAULTS,
            schema.CONFIG_SCHEMAS,
            schema.FLAT_TO_MODULE_KEY,
            schema.SECRET_CONFIG_KEYS,
            schema.SECRET_ENTRY_FIELDS,
        ) = orig


@pytest.fixture
def restore_manifest():
    """Restore ``plugin.framework.config_schema`` manifest globals after a test."""
    with restored_manifest() as schema:
        yield schema


@pytest.fixture(scope="session", autouse=True)
def _ensure_manifest_modules_for_pytest():
    """Populate config_schema when plugin/_manifest.py has not been generated.

    Bare ``pytest`` without ``make manifest`` leaves ``config_schema.MODULES``
    empty, causing config lookups to raise ``ConfigError``; loading once per
    session keeps every test file off that path.
    """
    from plugin.framework import config_schema

    if not config_schema.MODULES:
        from scripts.generate_manifest import load_sorted_modules

        config_schema.set_manifest_modules(load_sorted_modules())


@pytest.fixture(autouse=True)
def _stub_gc_policy_install_for_headless_tests(request, monkeypatch):
    """Bootstrap unit tests must not leave GC disabled for the rest of the xdist worker."""
    from plugin.framework import gc_policy

    if not hasattr(gc_policy, "_real_install"):
        gc_policy._real_install = gc_policy.install

    mod_name = getattr(request.module, "__name__", "")
    if mod_name in _GC_POLICY_INSTALL_MODULES:
        yield
        return

    def _noop_install(_executor: Any) -> bool:
        return False

    monkeypatch.setattr(gc_policy, "install", _noop_install)
    yield


@pytest.fixture(autouse=True)
def _reset_main_thread_policy_for_tests():
    """Ensure MainThread policy, designated thread, context, AsyncCallback, and queued posts do not leak across tests."""
    from tests.harness.main_thread import reset_main_thread

    # Reset before the test too: a background thread from the previous test can post late.
    reset_main_thread()
    try:
        yield
    finally:
        reset_main_thread()


@pytest.fixture(autouse=True)
def _writeragent_bootstrap_isolation(request):
    """Save/restore bootstrap flag, app registries and event-bus subscriptions; bind WriterAgent for headless pytest."""
    mod_file = getattr(request.module, "__file__", "") or ""
    if mod_file.endswith("_uno.py"):
        yield
        return

    import plugin.app as app_module
    import plugin.bootstrap as bootstrap_mod
    from plugin.framework.event_bus import get_event_bus

    # Bootstrap subscribes module handlers (menu:update, config:changed) on the
    # process-wide bus. Without the restore, each bootstrapping test adds another
    # copy, and one later save() fans out into hundreds of queued menu-icon posts
    # that block main.post(). Subscriptions first made during a test at import
    # time or by an install-once call (editor_host, install_geometric_recalc) are
    # dropped too and do not come back, so a later test that needs one must
    # subscribe it itself.
    bus = get_event_bus()
    with bus._lock:
        prev_subscribers = {event: list(entries) for event, entries in bus._subscribers.items()}

    prev_initialized = bootstrap_mod.bootstrap_initialized()
    prev_err = bootstrap_mod.bootstrap_error()
    prev_services = app_module._services
    prev_tools = app_module._tools
    prev_modules = list(app_module._modules)
    prev_listener = app_module._terminate_listener
    prev_finish = app_module._finish
    prev_prompt_hooks = app_module._prompt_hooks

    from plugin.main import bind

    bind()

    try:
        yield
    finally:
        with bus._lock:
            bus._subscribers.clear()
            bus._subscribers.update(prev_subscribers)
        if prev_initialized:
            bootstrap_mod.mark_initialized()
        else:
            bootstrap_mod.mark_uninitialized()
        if prev_err is not None:
            bootstrap_mod.set_bootstrap_error(prev_err)
        else:
            bootstrap_mod.clear_bootstrap_error()
        app_module._services = prev_services
        app_module._tools = prev_tools
        app_module._modules[:] = prev_modules
        app_module._terminate_listener = prev_listener
        app_module._finish = prev_finish
        app_module._prompt_hooks = prev_prompt_hooks


@pytest.fixture(autouse=True)
def _register_prompt_hooks_for_tests():
    """Register prompt normalizers so config validation matches runtime."""
    from plugin.writeragent_hooks import register_writeragent_prompt_hooks

    register_writeragent_prompt_hooks()
    yield


@pytest.fixture(autouse=True)
def _install_sandbox_alias_authorizer_for_tests():
    from plugin.scripting.sandbox_imports import install_alias_authorizer

    install_alias_authorizer()
    yield


@pytest.fixture(autouse=True)
def _drain_script_runner_between_tests():
    """A script left running on its thread would make the runner refuse the next test's script."""
    try:
        from plugin.scripting.venv.script_runner import RUNNER
    except ImportError:
        yield
        return

    RUNNER.drain()
    yield
    RUNNER.drain()


def pytest_runtest_teardown(item, nextitem) -> None:
    """Drain the script runner even if a fixture setup failed mid-test."""
    try:
        from plugin.scripting.venv.script_runner import RUNNER
    except ImportError:
        return
    RUNNER.drain()


@pytest.fixture(autouse=True)
def _drain_scheduler_override_for_tests():
    from plugin.framework.async_stream import set_drain_scheduler_override
    previous = set_drain_scheduler_override(lambda: None)
    try:
        yield
    finally:
        set_drain_scheduler_override(previous)


@pytest.fixture(autouse=True)
def _reset_sentry_state_for_tests():
    """Ensure async drain guard sentry state does not leak across tests."""
    from plugin.framework.async_drain_guard import reset_sentry_state
    reset_sentry_state()
    try:
        yield
    finally:
        reset_sentry_state()


@pytest.fixture(autouse=True)
def _reset_package_extension_id_for_tests_between_tests():
    """A MagicMock ctx makes every package location truthy, so resolve_package_extension_id would pin the LibrePy id for later tests."""
    from plugin.framework.uno_context import reset_package_extension_id_for_tests

    reset_package_extension_id_for_tests()
    try:
        yield
    finally:
        reset_package_extension_id_for_tests()


@pytest.fixture(autouse=True)
def _reset_scratch_writer_registry_for_tests(request):
    """Clear mocked scratch-document UIDs between unit tests so reused mock ids like uid-1 never leak."""
    mod_file = getattr(request.module, "__file__", "") or ""
    if mod_file.endswith("_uno.py"):
        yield
        return

    from plugin.framework import scratch_writer

    def _clear() -> None:
        with scratch_writer._scratch_lock:
            scratch_writer._scratch_uids.clear()
            scratch_writer._scratch_loads = 0
            scratch_writer._after_loads.clear()

    _clear()
    try:
        yield
    finally:
        _clear()


_WORKER_ENV_VARS = ("WRITERAGENT_IS_WORKER", "WRITERAGENT_COMPUTE_WORKER")
for _worker_var in _WORKER_ENV_VARS:
    os.environ.pop(_worker_var, None)


@pytest.fixture(autouse=True)
def _isolate_worker_env_vars():
    """Start every test as the LibreOffice host, not a compute worker.

    Worker env markers set at import time make the whole xdist process look like
    a compute worker and trip fail-closed guards in unrelated tests. Clear them
    before each test and after teardown; tests that need worker mode set vars explicitly.
    """
    for k in _WORKER_ENV_VARS:
        os.environ.pop(k, None)
    try:
        yield
    finally:
        for k in _WORKER_ENV_VARS:
            os.environ.pop(k, None)


def pytest_collection_modifyitems(config, items):
    """Drop leftover @native_test items so they are not counted as skipped.

    The real pytest/UNO split is ``--ignore-glob=*_uno.py`` (``make pytest`` /
    pyproject addopts). This hook still catches mixed modules such as
    ``test_uno_context.py`` that keep a few ``@native_test`` functions beside
    headless unit tests.
    """
    # This ensures that 'skipped' in pytest output only refers to actually disabled tests.
    def is_native(item):
        # 1. Check for the @native_test decorator attribute on the function
        func = getattr(item, "obj", None)
        if func and getattr(func, "_is_test", False):
            return True

        # 2. Check for pytest.mark.skip(reason="...native runner...")
        # This catches both module-level and function-level markers
        for marker in item.iter_markers(name="skip"):
            reason = str(marker.kwargs.get("reason", ""))
            if "native runner" in reason or "Run by native runner" in reason:
                return True
        return False

    items[:] = [item for item in items if not is_native(item)]


def _file_url_to_system_path_without_pyuno(url: str) -> str:
    """Like pyuno.fileUrlToSystemPath, for venvs that cannot import LibreOffice's pyuno (macOS, Windows).

    Tip: a bare MagicMock here returns a mock object, which the code then treats as a path.
    LibreOffice refuses a remote host on Linux/macOS and maps it to a UNC path on Windows.
    """
    from urllib.parse import urlparse

    from plugin.framework.url_utils import path_from_file_url

    host = urlparse(url).netloc.lower()
    if host not in ("", "localhost") and os.name != "nt":
        raise RuntimeError("Couldn't convert %s to a system path" % url)
    path = path_from_file_url(url)
    if path is None:
        raise RuntimeError("Couldn't convert %s to a system path" % url)
    return path


def _system_path_to_file_url_without_pyuno(path: str) -> str:
    """Like pyuno.systemPathToFileUrl, for venvs that cannot import LibreOffice's pyuno (macOS, Windows).

    pyuno returns a relative path unchanged.
    """
    from plugin.framework.url_utils import path_to_file_url

    return path_to_file_url(path) if os.path.isabs(path) else path


# Create a mock for uno to prevent ModuleNotFoundError in headless tests
_mock_uno = MagicMock()
try:
    import pyuno

    _mock_uno.fileUrlToSystemPath = MagicMock(side_effect=pyuno.fileUrlToSystemPath)
    _mock_uno.systemPathToFileUrl = MagicMock(side_effect=pyuno.systemPathToFileUrl)
except Exception:
    _mock_uno.fileUrlToSystemPath = MagicMock(side_effect=_file_url_to_system_path_without_pyuno)
    _mock_uno.systemPathToFileUrl = MagicMock(side_effect=_system_path_to_file_url_without_pyuno)
_mock_uno.createUnoStruct = MagicMock(side_effect=lambda _name, *a, **kw: types.SimpleNamespace(**kw))
sys.modules["uno"] = _mock_uno


class MockUnohelperBase:
    pass


_uh = types.ModuleType("unohelper")
_uh.Base = MockUnohelperBase
_uh.ImplementationHelper = MagicMock
sys.modules["unohelper"] = _uh

def _create_mock_module(name):
    mod = types.ModuleType(name)
    sys.modules[name] = mod
    return mod


class MockBase:
    pass

# Unique mock classes for UNO interfaces to avoid TypeError during multiple inheritance
class MockXProofreader: pass
class MockXFlatParagraph: pass
class MockXPropertySet: pass
class MockXLinguServiceEventBroadcaster: pass
class MockXSupportedLocales: pass
class MockXServiceDisplayName: pass
class MockXServiceInfo: pass
class MockXServiceName: pass
class MockXUndoAction: pass
class MockXUndoManagerListener: pass
class MockPropertyValue:
    def __init__(self, Name=None, Value=None):
        self.Name = Name
        self.Value = Value


@pytest.fixture(autouse=True)
def _disable_dev_llm_prefix_for_deterministic_http_tests():
    """Real dev bundles prepend a system prompt; keep unit test request JSON stable."""
    with patch(
        "plugin.framework.client.response_normalizers.should_prepend_dev_llm_system_prefix",
        return_value=False,
    ):
        yield


@pytest.fixture(autouse=True)
def _cleanup_history_keepers():
    """Ensure SQLite history WAL keeper connections do not leak across tests."""
    from plugin.chatbot.history_db import reset_history_keepers_for_tests

    reset_history_keepers_for_tests()
    try:
        yield
    finally:
        reset_history_keepers_for_tests()


@pytest.fixture(autouse=True)
def _isolate_logging_state(_setup_grammar_persistence_test_env):
    """Own and restore logging state around every test.

    Owns handlers, levels, and ``propagate`` on ``writeragent``, ``plugin``, and
    the root logger, plus ``debug_log_path``, ``enable_agent_log``, and the
    debug handler slot. Enables propagation on ``writeragent`` so pytest's
    ``caplog`` fixture captures its records.

    Requests ``_setup_grammar_persistence_test_env`` so this fixture tears down
    first: ``init_logging`` attaches the debug file handler to ``plugin`` (not
    root), so handlers must be closed before the temp config dir is removed.
    """
    import logging

    from plugin.framework import logging as logging_mod

    shared = logging_mod._shared()
    old_debug_log_path = shared["debug_log_path"]
    old_enable_agent_log = shared["enable_agent_log"]

    wa_logger = logging.getLogger("writeragent")
    root_logger = logging.getLogger()
    plugin_logger = logging.getLogger("plugin")

    old_wa_propagate = wa_logger.propagate
    old_wa_handlers = list(wa_logger.handlers)
    old_wa_level = wa_logger.level
    old_root_handlers = list(root_logger.handlers)
    old_root_level = root_logger.level
    old_plugin_propagate = plugin_logger.propagate
    old_plugin_handlers = list(plugin_logger.handlers)
    old_plugin_level = plugin_logger.level

    wa_logger.propagate = True
    try:
        yield
    finally:
        shared = logging_mod._shared()
        shared["debug_log_path"] = old_debug_log_path
        shared["enable_agent_log"] = old_enable_agent_log
        # Reset rather than restore: any previous handler may already be closed.
        logging_mod._debug_slot()["handler"] = None

        for logger, saved_handlers in (
            (wa_logger, old_wa_handlers),
            (root_logger, old_root_handlers),
            (plugin_logger, old_plugin_handlers),
        ):
            for h in list(logger.handlers):
                if h not in saved_handlers:
                    logger.removeHandler(h)
                    try:
                        h.close()
                    except Exception:
                        pass
            for h in saved_handlers:
                if h not in logger.handlers:
                    logger.addHandler(h)

        # init_logging and some tests change these levels; a leaked WARNING level
        # would drop INFO records that later caplog tests assert on.
        wa_logger.propagate = old_wa_propagate
        wa_logger.setLevel(old_wa_level)
        root_logger.setLevel(old_root_level)
        plugin_logger.propagate = old_plugin_propagate
        plugin_logger.setLevel(old_plugin_level)


@pytest.fixture(autouse=True)
def _clear_known_secrets_between_tests():
    """Clear registered known secrets before and after every test."""
    from plugin.framework.log_redaction import clear_known_secrets

    clear_known_secrets()
    try:
        yield
    finally:
        clear_known_secrets()


@pytest.fixture(autouse=True)
def _redact_caplog_output(request):
    """Apply RedactingFormatter to caplog, matching writeragent_debug.log."""
    if "caplog" not in request.fixturenames:
        yield
        return
    from plugin.framework.log_redaction import RedactingFormatter

    caplog = request.getfixturevalue("caplog")
    old_formatter = caplog.handler.formatter
    caplog.handler.setFormatter(RedactingFormatter("%(levelname)-8s %(name)s:%(filename)s:%(lineno)d %(message)s"))
    try:
        yield
    finally:
        caplog.handler.setFormatter(old_formatter)


@pytest.fixture(autouse=True)
def _suppress_unmocked_extension_update_checks(request):
    """Headless unit tests outside test_extension_update_check must not spawn background update workers."""
    if "test_extension_update_check" in getattr(request.module, "__name__", ""):
        yield
        return
    with patch("plugin.chatbot.extension_update_check.schedule_extension_update_check_once"):
        yield



com = _create_mock_module("com")
sun = _create_mock_module("com.sun")
star = _create_mock_module("com.sun.star")
sys.modules["com.sun.star"].__path__ = []  # Make it act as a package

awt = _create_mock_module("com.sun.star.awt")


class MockSize:
    def __init__(self, width=0, height=0):
        self.Width = width
        self.Height = height

    def __eq__(self, other: object) -> bool:
        return isinstance(other, MockSize) and self.Width == other.Width and self.Height == other.Height

    def __repr__(self) -> str:
        return f"Size({self.Width}, {self.Height})"


class MockPoint:
    def __init__(self, x=0, y=0):
        self.X = x
        self.Y = y

    def __eq__(self, other: object) -> bool:
        return isinstance(other, MockPoint) and self.X == other.X and self.Y == other.Y

    def __repr__(self) -> str:
        return f"Point({self.X}, {self.Y})"


class MockRectangle:
    def __init__(self, x=0, y=0, width=0, height=0):
        self.X = x
        self.Y = y
        self.Width = width
        self.Height = height


setattr(awt, "Point", MockPoint)
setattr(awt, "Rectangle", MockRectangle)
setattr(awt, "Size", MockSize)
setattr(awt, "FontWeight", MockBase)
font_slant = _create_mock_module("com.sun.star.awt.FontSlant")
font_slant.NONE = 0
font_slant.OBLIQUE = 1
font_slant.ITALIC = 2
setattr(awt, "FontSlant", font_slant)
setattr(awt, "XMouseListener", MockBase)


class MockAttributeData:
    """com.sun.star.xml.AttributeData: one entry of a shape's UserDefinedAttributes."""

    def __init__(self):
        self.Namespace = ""
        self.Type = ""
        self.Value = ""


xml_mod = _create_mock_module("com.sun.star.xml")
setattr(xml_mod, "AttributeData", MockAttributeData)

text = _create_mock_module("com.sun.star.text")
sys.modules["com.sun.star.text"].__path__ = []
sys.modules["com.sun.star.text.TextContentAnchorType"] = _create_mock_module("com.sun.star.text.TextContentAnchorType")
setattr(sys.modules["com.sun.star.text.TextContentAnchorType"], "AS_CHARACTER", MockBase)
setattr(sys.modules["com.sun.star.text.TextContentAnchorType"], "AT_FRAME", MockBase)
setattr(sys.modules["com.sun.star.text.TextContentAnchorType"], "AT_PAGE", MockBase)
setattr(sys.modules["com.sun.star.text.TextContentAnchorType"], "AT_PARAGRAPH", MockBase)
setattr(sys.modules["com.sun.star.text.TextContentAnchorType"], "AT_CHARACTER", MockBase)
rel_orientation = _create_mock_module("com.sun.star.text.RelOrientation")
rel_orientation.PAGE_FRAME = 7
rel_orientation.PAGE_PRINT_AREA = 8
rel_orientation.PAGE_PRINT_AREA_BOTTOM = 10
rel_orientation.PAGE_PRINT_AREA_TOP = 11

control_char = _create_mock_module("com.sun.star.text.ControlCharacter")
setattr(control_char, "PARAGRAPH_BREAK", 0)
setattr(control_char, "APPEND_PARAGRAPH", 5)


class MockGraphicCrop:
    def __init__(self, Top: int = 0, Bottom: int = 0, Left: int = 0, Right: int = 0) -> None:
        self.Top = Top
        self.Bottom = Bottom
        self.Left = Left
        self.Right = Right


setattr(text, "GraphicCrop", MockGraphicCrop)
setattr(text, "XFlatParagraph", MockXFlatParagraph)

linguistic = _create_mock_module("com.sun.star.linguistic2")
setattr(linguistic, "XProofreader", MockXProofreader)
setattr(linguistic, "XSupportedLocales", MockXSupportedLocales)
setattr(linguistic, "XLinguServiceEventBroadcaster", MockXLinguServiceEventBroadcaster)

beans = _create_mock_module("com.sun.star.beans")
setattr(beans, "PropertyValue", MockPropertyValue)
setattr(beans, "NamedValue", MockPropertyValue)
setattr(beans, "XPropertySet", MockXPropertySet)
setattr(beans, "UnknownPropertyException", type("UnknownPropertyException", (Exception,), {}))

sheet = _create_mock_module("com.sun.star.sheet")
setattr(sheet, "ConditionOperator", MockBase)
setattr(sheet, "ConditionOperator2", MockBase)
setattr(sheet, "FilterOperator2", MockBase)

formula_result = _create_mock_module("com.sun.star.sheet.FormulaResult")
formula_result.ERROR = 4
setattr(sheet, "FormulaResult", formula_result)


class MockCellFlags:
    FORMULA = 16


setattr(sheet, "CellFlags", MockCellFlags)

border = _create_mock_module("com.sun.star.sheet.Border")
for b in ("TOP", "BOTTOM", "LEFT", "RIGHT"):
    setattr(border, b, b)
setattr(sheet, "Border", border)

table = _create_mock_module("com.sun.star.table")


class MockCellAddress:
    def __init__(self, Sheet: int = 0, Column: int = 0, Row: int = 0) -> None:
        self.Sheet = Sheet
        self.Column = Column
        self.Row = Row


setattr(table, "CellAddress", MockCellAddress)
setattr(table, "BorderLine", MockBase)
setattr(table, "BorderLine2", MockBase)
setattr(table, "BorderLineStyle", MockBase)
setattr(table, "CellRangeAddress", MockBase)
setattr(table, "TableSortField", MockBase)

cell_content_type = _create_mock_module("com.sun.star.table.CellContentType")
cell_content_type.EMPTY = 0
cell_content_type.VALUE = 1
cell_content_type.TEXT = 2
cell_content_type.FORMULA = 3
setattr(table, "CellContentType", cell_content_type)

cell_hori_justify = _create_mock_module("com.sun.star.table.CellHoriJustify")
cell_hori_justify.STANDARD = 0
cell_hori_justify.LEFT = 1
cell_hori_justify.CENTER = 2
cell_hori_justify.RIGHT = 3
cell_hori_justify.BLOCK = 4
setattr(table, "CellHoriJustify", cell_hori_justify)

lang = _create_mock_module("com.sun.star.lang")

util = _create_mock_module("com.sun.star.util")
setattr(util, "XModifyListener", MockBase)  # ReviewModifyListener in review_view_attachment subclasses it


class MockXEventListener:
    pass


setattr(lang, "XEventListener", MockXEventListener)
setattr(lang, "XServiceDisplayName", MockXServiceDisplayName)
setattr(lang, "XServiceInfo", MockXServiceInfo)
setattr(lang, "XServiceName", MockXServiceName)
setattr(lang, "XInitialization", MockBase)
setattr(lang, "Locale", MockBase)

uno_mod = _create_mock_module("com.sun.star.uno")
container = _create_mock_module("com.sun.star.container")


# Same names, bases and initialiser rule as the classes pyuno builds. __name__ is the full UNO
# name and the bases follow the IDL (createClass in pyuno/source/module/pyuno_except.cxx), so a
# narrow except catches here what it catches in LibreOffice. Positional arguments are all or
# none (fillStruct in pyuno_module.cxx). Keyword and copy construction are not modelled.
def _uno_exception(module: types.ModuleType, name: str, base: type[Exception], **members: Any) -> type[Exception]:
    defaults = {**getattr(base, "_uno_members", {}), **members}

    def __init__(self, *args):
        if args and len(args) != len(defaults):
            raise _UnoRuntimeException(f"{type(self).__name__} takes 0 or {len(defaults)} arguments, got {len(args)}", None)
        Exception.__init__(self, *args)
        for member, value in zip(defaults, args or defaults.values(), strict=True):
            setattr(self, member, value)

    def __str__(self):
        return self.Message

    cls = type(f"{module.__name__}.{name}", (base,), {"_uno_members": defaults, "__init__": __init__, "__str__": __str__})
    setattr(module, name, cls)
    return cls


_UnoException = _uno_exception(uno_mod, "Exception", Exception, Message="", Context=None)
_UnoRuntimeException = _uno_exception(uno_mod, "RuntimeException", _UnoException)
_uno_exception(lang, "DisposedException", _UnoRuntimeException)
_uno_exception(lang, "IllegalArgumentException", _UnoRuntimeException, ArgumentPosition=0)
_uno_exception(lang, "IndexOutOfBoundsException", _UnoException)
_uno_exception(container, "NoSuchElementException", _UnoException)
_uno_exception(util, "MalformedNumberFormatException", _UnoException, CheckPos=0)
_uno_exception(util, "NotNumericException", _UnoException)

class MockXSidebarPanel: pass
class MockXToolPanel: pass
class MockXUIElement: pass
class MockXUIElementFactory: pass


class MockImageType:
    SIZE_DEFAULT = 0
    SIZE_LARGE = 1
    SIZE_32 = 2


ui_mod = _create_mock_module("com.sun.star.ui")
setattr(ui_mod, "XSidebarPanel", MockXSidebarPanel)
setattr(ui_mod, "XToolPanel", MockXToolPanel)
setattr(ui_mod, "XUIElement", MockXUIElement)
setattr(ui_mod, "XUIElementFactory", MockXUIElementFactory)
setattr(ui_mod, "ImageType", MockImageType)


class MockXActionListener:
    pass


class MockXItemListener:
    pass


class MockXKeyListener:
    pass


class MockXTextListener:
    pass


class MockXWindowListener:
    pass


class MockXTopWindowListener:
    pass


class MockXFocusListener:
    pass


setattr(awt, "XActionListener", MockXActionListener)
setattr(awt, "XItemListener", MockXItemListener)
setattr(awt, "XKeyListener", MockXKeyListener)
setattr(awt, "XTextListener", MockXTextListener)
setattr(awt, "XWindowListener", MockXWindowListener)
setattr(awt, "XTopWindowListener", MockXTopWindowListener)
setattr(awt, "XFocusListener", MockXFocusListener)
setattr(awt, "WindowDescriptor", MockBase)

awt_window_class = _create_mock_module("com.sun.star.awt.WindowClass")
setattr(awt_window_class, "CONTAINER", 0)
setattr(awt_window_class, "TOP", 1)

class MockXJobExecutor: pass
class MockXJob: pass
class MockXDispatch: pass
class MockXDispatchProvider: pass
class MockXStatusListener: pass
class MockXInteractionHandler: pass
class MockPasswordRequest(Exception): pass
class MockChangedByOthersRequest(Exception): pass
class MockLockedOnSavingRequest(Exception): pass
class MockOwnLockOnDocumentRequest(Exception): pass

task = _create_mock_module("com.sun.star.task")
setattr(task, "XJobExecutor", MockXJobExecutor)
setattr(task, "XJob", MockXJob)
setattr(task, "XInteractionHandler", MockXInteractionHandler)
setattr(task, "PasswordRequest", MockPasswordRequest)

frame = _create_mock_module("com.sun.star.frame")
_dispatch_result_state = _create_mock_module("com.sun.star.frame.DispatchResultState")
setattr(_dispatch_result_state, "FAILURE", 0)
setattr(_dispatch_result_state, "SUCCESS", 1)
setattr(_dispatch_result_state, "DONTKNOW", 2)
setattr(frame, "DispatchDescriptor", MockBase)
setattr(frame, "DispatchResultState", _dispatch_result_state)
setattr(frame, "XDispatch", MockXDispatch)
setattr(frame, "XDispatchProvider", MockXDispatchProvider)
setattr(frame, "XStatusListener", MockXStatusListener)
setattr(frame, "XTerminateListener", MockBase)

# Shared UNO mock modules loaded once for the session.
document = _create_mock_module("com.sun.star.document")
_uno_exception(document, "EmptyUndoStackException", _UnoException)
setattr(document, "ChangedByOthersRequest", MockChangedByOthersRequest)
setattr(document, "LockedOnSavingRequest", MockLockedOnSavingRequest)
setattr(document, "OwnLockOnDocumentRequest", MockOwnLockOnDocumentRequest)
setattr(document, "XUndoAction", MockXUndoAction)
setattr(document, "XUndoManagerListener", MockXUndoManagerListener)
_style = _create_mock_module("com.sun.star.style")
setattr(_style, "DropCapFormat", MockBase)
setattr(_style, "LineSpacing", MockBase)
setattr(_style, "TabStop", MockBase)
# Real UNO values: page.py and table_nesting.py import these at load and compare them with, or write
# them into, mocked properties.
_break_type = _create_mock_module("com.sun.star.style.BreakType")
setattr(_break_type, "NONE", 0)
setattr(_break_type, "PAGE_BEFORE", 4)
_page_style_layout = _create_mock_module("com.sun.star.style.PageStyleLayout")
for _idx, _layout_name in enumerate(("ALL", "LEFT", "RIGHT", "MIRRORED")):
    setattr(_page_style_layout, _layout_name, _idx)
_size_type = _create_mock_module("com.sun.star.text.SizeType")
setattr(_size_type, "VARIABLE", 0)
setattr(_size_type, "MIN", 2)
setattr(_create_mock_module("com.sun.star.ui.UIElementType"), "TOOLPANEL", 7)
class MockXTransferable:
    pass


datatransfer = _create_mock_module("com.sun.star.datatransfer")
setattr(datatransfer, "XTransferable", MockXTransferable)
clipboard = _create_mock_module("com.sun.star.datatransfer.clipboard")


class MockDate:
    Year = 2024
    Month = 1
    Day = 1


class MockXClipboardListener:
    pass


class MockXCallback:
    pass


class MockXContextMenuInterceptor:
    pass


class MockActionTriggerSeparatorType:
    LINE = 0
    SPACE = 1
    LINEBREAK = 2


class MockSystemShellExecuteFlags:
    DEFAULTS = 0
    NO_SYSTEM_ERROR_MESSAGE = 1
    URIS_ONLY = 2


class MockDataFlavor:
    def __init__(self, MimeType: str = "", HumanPresentableName: str = "", DataType: Any = None) -> None:
        self.MimeType = MimeType
        self.HumanPresentableName = HumanPresentableName
        self.DataType = DataType


class MockEnhancedCustomShapeAdjustmentValue:
    Value: Any = 0
    State: Any = None


setattr(ui_mod, "XContextMenuInterceptor", MockXContextMenuInterceptor)
setattr(ui_mod, "ActionTriggerSeparatorType", MockActionTriggerSeparatorType)
_ctx_menu_action = _create_mock_module("com.sun.star.ui.ContextMenuInterceptorAction")
setattr(_ctx_menu_action, "IGNORED", 0)
setattr(_ctx_menu_action, "CANCELLED", 1)
setattr(_ctx_menu_action, "EXECUTE_MODIFIED", 2)
setattr(_ctx_menu_action, "CONTINUE_MODIFIED", 3)
_system_mod = _create_mock_module("com.sun.star.system")
setattr(_system_mod, "SystemShellExecuteFlags", MockSystemShellExecuteFlags)
setattr(datatransfer, "DataFlavor", MockDataFlavor)
_drawing_mod = _create_mock_module("com.sun.star.drawing")
setattr(_drawing_mod, "EnhancedCustomShapeAdjustmentValue", MockEnhancedCustomShapeAdjustmentValue)
setattr(_create_mock_module("com.sun.star.drawing.FillStyle"), "NONE", 0)
setattr(_create_mock_module("com.sun.star.drawing.LineStyle"), "NONE", 0)
setattr(util, "Date", MockDate)
for _util_struct in ("DateTime", "DateTimeWithTimezone", "DateWithTimezone", "Duration", "Time"):
    setattr(util, _util_struct, MockBase)
setattr(clipboard, "XClipboardListener", MockXClipboardListener)
setattr(awt, "XCallback", MockXCallback)
# unohelper.Base is also its own sys.modules entry.
sys.modules["unohelper.Base"] = MockUnohelperBase

# Some test modules replace these entries at import (for example unohelper = MagicMock()).
# The next module then subclasses MagicMock and collection dies with a metaclass conflict.
# Snapshot the session shells and put them back before each test module imports.
_PYTEST_UNO_SHELLS = {
    name: mod
    for name, mod in list(sys.modules.items())
    if name in ("uno", "unohelper")
    or name.startswith("unohelper.")
    or name == "com"
    or name.startswith("com.")
}
# Attribute writes on the shared module object (not a replacement of the module)
# survive putting the same object back into sys.modules. Re-apply the originals.
_PYTEST_UNO_ATTRS: list[tuple[types.ModuleType, str, object]] = []
for _mod in _PYTEST_UNO_SHELLS.values():
    if not isinstance(_mod, types.ModuleType):
        continue
    for _attr, _val in list(vars(_mod).items()):
        if _attr.startswith("_"):
            continue
        _PYTEST_UNO_ATTRS.append((_mod, _attr, _val))


def _restore_pytest_uno_shells() -> None:
    # unohelper is the one that breaks the next module: a test file assigns
    # sys.modules['unohelper'] = MagicMock(), then a later import subclasses
    # MagicMock together with a real interface class.
    for name in ("uno", "unohelper", "unohelper.Base"):
        mod = _PYTEST_UNO_SHELLS.get(name)
        if mod is not None:
            sys.modules[name] = mod
    for name, mod in _PYTEST_UNO_SHELLS.items():
        if name in ("uno", "unohelper", "unohelper.Base"):
            continue
        # Leave intentional replacements alone (test_errors swaps table for a
        # MagicMock that must still be in place when its tests run). Only put
        # back a shell another module already removed.
        if sys.modules.get(name) is None:
            sys.modules[name] = mod
    for mod, attr, val in _PYTEST_UNO_ATTRS:
        installed = sys.modules.get(getattr(mod, "__name__", ""))
        if installed is mod and getattr(mod, attr, None) is not val:
            setattr(mod, attr, val)


def pytest_collectstart(collector):
    """Restore session UNO shells immediately before a test module is imported.

    pytest_collect_file runs when the collector is created, which can be long
    before import. collectstart on the module runs inside collection, just
    before Module._getobj imports the file. Test modules that assign
    sys.modules['unohelper'] = MagicMock() would otherwise leak into the next
    file and break unohelper.Base multiple inheritance.
    """
    path = getattr(collector, "path", None)
    if path is not None and str(path).endswith(".py"):
        _restore_pytest_uno_shells()


@pytest.fixture(autouse=True)
def _setup_grammar_persistence_test_env():
    """Isolate grammar persistence AND the config path for every test, so no test can leak
    files into mock-derived paths."""
    from plugin.framework import config as config_mod
    from plugin.writer.locale import grammar_persistence
    import shutil
    import tempfile

    # Reset doc instances to ensure fresh initialization per test
    old_doc_instances = dict(grammar_persistence.grammar_registry.doc_persistence_instances)
    grammar_persistence.grammar_registry.doc_persistence_instances.clear()

    tmp_dir = tempfile.mkdtemp()
    # Seed the resolved-config-path cache too. Patching the user_config_dir attribute below does
    # NOT reach callers that bound it via `from plugin.framework.config import user_config_dir`
    # (e.g. plugin/chatbot/memory.py) — those still resolve the path from the mocked UNO ctx, and
    # MagicMock's default __fspath__ yields a relative "MagicMock/<name>/<id>" path that
    # MemoryStore's makedirs then creates inside the repo. Seeding the module-level cache routes
    # every resolver through this per-test temp dir instead.
    # Save the path before reset — reset_config_for_tests() clears _resolved_config_path.
    old_resolved = config_mod._resolved_config_path
    config_mod.reset_config_for_tests()
    config_mod._resolved_config_path = os.path.join(tmp_dir, "writeragent.json")
    try:
        with patch("plugin.framework.config.user_config_dir", return_value=tmp_dir):
            yield
    finally:
        config_mod.reset_config_for_tests()
        config_mod._resolved_config_path = old_resolved

        # Clean up
        grammar_persistence.grammar_registry.doc_persistence_instances.clear()
        shutil.rmtree(tmp_dir, ignore_errors=True)
        grammar_persistence.grammar_registry.doc_persistence_instances.update(old_doc_instances)



def _is_xdist_worker(session) -> bool:
    """xdist workers have ``config.workerinput``; the controller and plain pytest do not."""
    return getattr(session.config, "workerinput", None) is not None


def _repo_magic_mock_dir() -> str:
    # tests/conftest.py sits one level below the repo root (older triple dirname
    # pointed at the parent of the repo and never cleaned anything).
    return os.path.join(os.path.dirname(os.path.dirname(__file__)), "MagicMock")


def pytest_configure(config):
    """Arm opt-in CI hang diagnostics (no-op unless WRITERAGENT_CI_DEBUG=1)."""
    from tests.harness.ci_debug import start_ci_debug

    start_ci_debug()


def pytest_runtest_logstart(nodeid, location):
    from tests.harness.ci_debug import log_ci_debug
    from tests.harness.pytest_progress import on_runtest_logstart

    log_ci_debug(f"start {nodeid}")
    on_runtest_logstart(nodeid)


def pytest_runtest_logfinish(nodeid, location):
    from tests.harness.ci_debug import log_ci_debug
    from tests.harness.pytest_progress import on_runtest_logfinish

    log_ci_debug(f"end {nodeid}")
    on_runtest_logfinish(nodeid)


def _rewrite_own_slice_of_tests(session: pytest.Session) -> None:
    """Share out the assertion rewriting of a full xdist run on a fresh checkout.

    Every worker imports every test file in the same order, so on a checkout with no cached
    ``.pyc`` files (CI, a new worktree) each one would rewrite all 800 of them. Here each worker
    first writes the ``.pyc`` files of its own slice, and then imports mostly finished ones.
    A file another worker has not finished yet is rewritten by the import as usual.
    """
    if session.config.args != ["tests"] or sys.dont_write_bytecode:
        return
    from _pytest.assertion import rewrite

    state = session.config.stash[rewrite.assertstate_key]
    tests_dir = session.config.rootpath / "tests"
    files = [path for path in tests_dir.rglob("test_*.py") if not path.name.endswith("_uno.py")]
    files.sort(key=lambda path: (-path.stat().st_size, path))
    worker = int(os.environ["PYTEST_XDIST_WORKER"].removeprefix("gw"))
    for path in files[worker :: int(os.environ["PYTEST_XDIST_WORKER_COUNT"])]:
        cache_dir = rewrite.get_cache_dir(path)
        pyc = cache_dir / (path.stem + rewrite.PYC_TAIL)
        if rewrite._read_pyc(path, pyc) is None and rewrite.try_makedirs(cache_dir):
            try:
                source_stat, code = rewrite._rewrite_test(path, session.config)
            except SyntaxError:
                continue  # collecting the file reports it
            rewrite._write_pyc(state, code, source_stat, pyc)


def pytest_sessionstart(session):
    """Clean leftover ``MagicMock/`` dirs from accidental mock stringification.

    Autouse config-path isolation prevents new litter. Sweep only on the controller:
    under xdist every worker also runs this hook, and concurrent rmtree of the same
    path races.
    """
    if _is_xdist_worker(session):
        _rewrite_own_slice_of_tests(session)
        # Collecting only adds objects, so GC passes over the growing pile find nothing.
        gc.disable()
        return
    import shutil
    from tests.harness.pytest_progress import on_sessionstart

    on_sessionstart()
    magic_mock_dir = _repo_magic_mock_dir()
    if os.path.isdir(magic_mock_dir):
        shutil.rmtree(magic_mock_dir, ignore_errors=True)


def pytest_collection_finish(session):
    from tests.harness.pytest_progress import on_collection_finish

    on_collection_finish(len(session.items))
    # Take the ~27k collected tests out of every later GC pass. Each xdist worker holds all of
    # them until exit. With them, one gc.collect() takes about half a second, and the plugin
    # collects after every stream drain and document close.
    gc.enable()
    gc.collect()
    gc.freeze()


def pytest_runtest_logreport(report):
    """Heartbeat while xdist runs: dots/percent live on one \\r line and never appear under Make."""
    from tests.harness.pytest_progress import on_runtest_logreport

    on_runtest_logreport(report)


def _shutdown_harper_if_loaded() -> None:
    """Kill leftover harper-ls clients so an xdist worker can exit on Windows."""
    harper_mod = sys.modules.get("plugin.writer.locale.harper")
    if harper_mod is None:
        return
    shutdown = getattr(harper_mod, "shutdown_harper_runtime", None)
    if callable(shutdown):
        shutdown()


@pytest.fixture(autouse=True)
def _shutdown_harper_runtime_after_test():
    """Unit tests must not leave a harper-ls subprocess for worker teardown."""
    yield
    _shutdown_harper_if_loaded()


def pytest_sessionfinish(session, exitstatus):
    """Fail the run if isolation leaked a ``MagicMock/`` tree under the repo root."""
    from tests.harness.ci_debug import stop_ci_debug

    stop_ci_debug()
    _shutdown_harper_if_loaded()
    if _is_xdist_worker(session):
        return
    from tests.harness.pytest_progress import on_sessionfinish

    on_sessionfinish(exitstatus)
    if os.path.isdir(_repo_magic_mock_dir()):
        session.exitstatus = 1
        reporter = session.config.pluginmanager.get_plugin("terminalreporter")
        if reporter is not None:
            reporter.write_line(
                "MagicMock/ exists under the repo root after the suite — config path isolation leaked",
                red=True,
            )


def make_mock_send_button_listener(
    session: Any = None,
    ctx: Any = None,
    **overrides: Any,
) -> Any:
    """Build a SendButtonListener with real __init__ run and mocked controls."""
    from plugin.chatbot.panel import SendButtonListener
    from plugin.chatbot.panel_events import PanelEventsController

    if session is None:
        session = MagicMock()
        session.messages = []
    if ctx is None:
        ctx = MagicMock()

    with patch("plugin.framework.config.get_config", return_value=""), \
         patch("plugin.chatbot.audio_recorder.AudioRecorder.is_supported", return_value=True), \
         patch.object(PanelEventsController, "subscribe_mcp_events", lambda self: None):
        listener = SendButtonListener(
            ctx,
            MagicMock(),  # frame
            MagicMock(),  # send_control
            MagicMock(),  # stop_control
            MagicMock(),  # query_control
            MagicMock(),  # response_control
            MagicMock(),  # image_model_selector
            MagicMock(),  # model_selector
            MagicMock(),  # status_control
            session,
        )
    for k, v in overrides.items():
        setattr(listener, k, v)
    return listener


@pytest.fixture
def mock_send_listener():
    """Shared pytest fixture returning a mock SendButtonListener."""
    return make_mock_send_button_listener()


@pytest.fixture
def fresh_sandbox_sessions(monkeypatch):
    """Run the test against an empty sandbox session store.

    venv_sandbox reads its module-level SESSIONS on every call, so swapping in a
    new SessionStore gives the test no cached executors, init digests or LRU
    slots; monkeypatch puts the shared store back afterwards. DuckDB catalogs
    live in duckdb_sql, not in the store, so all of them are closed before and
    after the test. Otherwise a table one test creates would still exist for the
    next test that uses the same session id.
    """
    from plugin.scripting.venv import duckdb_sql, venv_sandbox

    store = venv_sandbox.SessionStore()
    monkeypatch.setattr(venv_sandbox, "SESSIONS", store)

    def _close_all_duckdb() -> None:
        for sid in list(duckdb_sql._SESSION_CONNECTIONS):
            duckdb_sql.close_session_duckdb(sid)

    _close_all_duckdb()
    yield store
    _close_all_duckdb()


class FakeKeystoreBackend:
    """In-memory keystore backend for unit tests."""

    label = "Fake Store"
    one_lock = False
    can_confirm_missing = True

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.get_calls = 0
        self.set_calls = 0
        self.delete_calls = 0
        self.fail_get = False
        self.fail_set = False
        self.fail_delete = False
        self.locked = False
        self.on_get = None
        self.last_cancel: Any = None

    def get(self, name: str, cancel: Any = None) -> str | None:
        self.get_calls += 1
        self.last_cancel = cancel
        if self.on_get is not None:
            self.on_get(name)
        if self.fail_get:
            from plugin.framework import keystore

            raise keystore.KeystoreError("read boom")
        if self.locked and name in self.store:
            from plugin.framework import keystore

            raise keystore.KeystoreLocked("locked")
        return self.store.get(name)

    def set(self, name: str, value: str) -> None:
        self.set_calls += 1
        if self.fail_set:
            from plugin.framework import keystore

            raise keystore.KeystoreError("write boom")
        self.store[name] = value

    def delete(self, name: str) -> None:
        self.delete_calls += 1
        if self.fail_delete:
            from plugin.framework import keystore

            raise keystore.KeystoreError("delete boom")
        self.store.pop(name, None)


@pytest.fixture
def fake_keystore():
    """Install a fresh in-memory FakeKeystoreBackend and reset keystore state after."""
    from plugin.framework import keystore

    backend = FakeKeystoreBackend()
    keystore.reset_for_tests(backend)
    try:
        yield backend
    finally:
        keystore.reset_for_tests()
