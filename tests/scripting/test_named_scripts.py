from unittest.mock import MagicMock, patch

import pytest

from plugin.scripting.domain_registry import SCRIPT_ORIGIN_DOCUMENT, SCRIPT_ORIGIN_USER
from plugin.scripting.named_scripts import (
    GET_NAMED_PYTHON_SCRIPT,
    LIST_NAMED_PYTHON_SCRIPTS,
    extract_library_source,
    host_get_named_python_script,
    host_list_named_python_scripts,
    python_identifier_from_script_name,
    script_body_hash,
)
from plugin.scripting.sandbox import build_sandbox_policy


def test_host_list_omits_workbook_init_script():
    listed = host_list_named_python_scripts(
        user_scripts={"Mine": "a = 1"},
        document_scripts={"INIT": "b = 1", "Init": "c = 1", "Hello": "d = 1"},
    )
    assert listed["document"] == ["Hello"]
    with pytest.raises(RuntimeError, match="INIT"):
        host_get_named_python_script(
            name="INIT",
            origin="document",
            known_hash=None,
            user_scripts={},
            document_scripts={"INIT": "b = 1"},
        )


def test_python_identifier_from_script_name():
    assert python_identifier_from_script_name("Hello World") == "Hello_World"
    assert python_identifier_from_script_name("  spaced  ") == "spaced"
    assert python_identifier_from_script_name("123 go!") == "_123_go"
    assert python_identifier_from_script_name("class") == "class_"
    assert python_identifier_from_script_name("a---b") == "a_b"
    assert python_identifier_from_script_name("***") == "_script"
    assert python_identifier_from_script_name("") == "_script"


def test_extract_library_source_drops_toplevel_calls():
    src = extract_library_source(
        "def add(a, b):\n"
        "    return a + b\n"
        "K = 3\n"
        "print('nope')\n"
        "wa.writer.apply_content(content=['x'], target='end')\n"
    )
    assert "def add" in src
    assert "K = 3" in src
    assert "apply_content" not in src
    assert "print" not in src


def test_extract_library_source_keeps_computed_assigns_and_rejects_loops():
    src = extract_library_source("FACTOR = 2\nSCALE = FACTOR * 2\n")
    assert "SCALE = FACTOR * 2" in src
    with pytest.raises(ValueError, match="lines 2"):
        extract_library_source("FACTOR = 2\nfor i in range(3):\n    pass\n")


def test_extract_library_source_rejects_calls_hidden_in_assignments():
    """Calls in assignments must not run while the library source is extracted."""
    with pytest.raises(ValueError, match="lines 2"):
        extract_library_source("K = 1\nx = print('nope')\n")
    with pytest.raises(ValueError, match="lines 1"):
        extract_library_source("label: str = input()\n")


def test_extract_library_source_keeps_lambda_body_calls():
    """A call inside a lambda does not run while the assignment loads."""
    src = extract_library_source("helper = lambda x: transform(x)\n")
    assert "lambda" in src
    assert "transform" in src
    src2 = extract_library_source("helper = lambda: transform()\n")
    assert "lambda" in src2
    assert "transform" in src2


def test_extract_library_source_rejects_calls_in_lambda_defaults():
    for code in (
        "helper = lambda x=wa.read(): x\n",
        "def f(x=lambda y=wa.read(): y):\n    pass\n",
        "class C:\n    F = lambda x=wa.read(): x\n",
        "class C(metaclass=lambda x=wa.read(): x):\n    pass\n",
        "helper = lambda x=(n := wa.read()): x\n",
    ):
        with pytest.raises(ValueError, match="not library definitions"):
            extract_library_source(code)

    from plugin.scripting.named_scripts import _eval_library
    from plugin.scripting.venv.venv_sandbox import _new_executor

    recorded = []

    def record():
        recorded.append(1)

    exe = _new_executor(build_sandbox_policy())
    exe.custom_tools["evil"] = record
    with pytest.raises(ValueError, match="not library definitions"):
        _eval_library(exe, "helper = lambda x=evil(): x\n", "Evil", "<wa.scripts.Test>")
    assert not recorded


def test_extract_library_source_rejects_class_import_time_calls():
    """evaluate_class_def runs bases, keywords, and class-body assignments."""
    kept = extract_library_source(
        "class Box:\n"
        "    SCALE = 2\n"
        "    def area(self):\n"
        "        return helper()\n"
    )
    assert "def area" in kept
    assert "helper" in kept
    with pytest.raises(ValueError, match="lines 2"):
        extract_library_source("class Box:\n    x = helper()\n")
    with pytest.raises(ValueError, match="lines 1"):
        extract_library_source("class Box(make()):\n    pass\n")
    with pytest.raises(ValueError, match="lines 1"):
        extract_library_source("class Box(metaclass=make()):\n    pass\n")
    with pytest.raises(ValueError, match="lines 2"):
        extract_library_source("class Box:\n    label: str = input()\n")


def test_extract_library_source_rejects_class_body_target_calls():
    for code in (
        "class C:\n    make().x = 1\n",
        "class C:\n    make().x: int = 1\n",
        "class C:\n    make()[0]: int = 1\n",
        "class C:\n    data[make()]: int = 1\n",
        "class C:\n    make().x: int\n",
        "class C:\n    data[make()]: int\n",
        "class C:\n    (holder := obj).x = 1\n",
        "class C:\n    a = make().b = 1\n",
        "class C:\n    make().b.c = 1\n",
        "class C:\n    items[make()].attr = 1\n",
    ):
        with pytest.raises(ValueError, match="lines 2"):
            extract_library_source(code)

    assert "obj.x = 1" in extract_library_source("class C:\n    obj.x = 1\n")
    assert "obj.x" in extract_library_source("class C:\n    obj.x: int = 1\n")
    assert "data[0]" in extract_library_source("class C:\n    data[0]: int = 1\n")
    assert "data[0]" in extract_library_source("class C:\n    data[0]: int\n")
    assert "side" in extract_library_source("class C:\n    data[lambda: side()]: int = 1\n")


def test_extract_library_source_rejects_module_walrus():
    """Module-level walrus expressions must be rejected so names never bind silently."""
    with pytest.raises(ValueError, match="lines 1"):
        extract_library_source("(count := 1)\n")
    src = extract_library_source("def f():\n    return 1\nprint('skip')\n")
    assert "def f" in src
    assert "print" not in src


def test_host_get_named_python_script_hash_short_circuit():
    code = "def add(a, b):\n    return a + b\n"
    digest = script_body_hash(code)
    out = host_get_named_python_script(
        name="Helpers",
        origin=SCRIPT_ORIGIN_USER,
        known_hash=digest,
        user_scripts={"Helpers": code},
        document_scripts={},
    )
    assert out["unchanged"] is True
    assert "code" not in out


def test_host_list_named_python_scripts_splits_origins():
    listing = host_list_named_python_scripts(
        user_scripts={"B": "1", "A": "2"},
        document_scripts={"Doc": "3"},
    )
    assert listing[SCRIPT_ORIGIN_USER] == ["A", "B"]
    assert listing["document"] == ["Doc"]


def test_run_venv_python_script_still_blocked():
    from plugin.scripting.host_rpc import execute_tool

    try:
        execute_tool("python_run_script", {"code": "1"})
        raise AssertionError("expected RuntimeError")
    except RuntimeError as exc:
        assert "cannot run from a venv script" in str(exc)


def test_sandbox_library_second_attr_does_not_refetch():
    from tests.scripting.sandbox_support import sandbox_run

    code = (
        "def add(a, b):\n"
        "    return a + b\n"
        "def mul(a, b):\n"
        "    return a * b\n"
        "print('side effect')\n"
    )
    calls: list[tuple[str, dict]] = []

    def fake_rpc(tool: str, **kwargs):
        calls.append((tool, kwargs))
        if tool == LIST_NAMED_PYTHON_SCRIPTS:
            return {"user": ["Helpers"], "document": []}
        if tool == GET_NAMED_PYTHON_SCRIPT:
            return {
                "unchanged": False,
                "hash": script_body_hash(code),
                "name": "Helpers",
                "origin": "user",
                "code": code,
            }
        raise AssertionError(tool)

    with patch("plugin.scripting.named_scripts.call_host_tool", side_effect=fake_rpc):
        res = sandbox_run(
            "import writeragent as wa\n"
            "result = wa.scripts.Helpers.add(1, 2) + wa.scripts.Helpers.mul(3, 4)\n"
        )
    assert res.get("status") == "ok", res
    assert res.get("result") == 15
    gets = [c for c in calls if c[0] == GET_NAMED_PYTHON_SCRIPT]
    assert len(gets) == 1


def test_getitem_uses_stored_title():
    from tests.scripting.sandbox_support import sandbox_run

    code = "def ping():\n    return 'ok'\n"

    def fake_rpc(tool: str, **kwargs):
        if tool == LIST_NAMED_PYTHON_SCRIPTS:
            return {"user": ["odd name"], "document": []}
        if tool == GET_NAMED_PYTHON_SCRIPT:
            assert kwargs["name"] == "odd name"
            return {
                "unchanged": False,
                "hash": script_body_hash(code),
                "name": "odd name",
                "origin": "user",
                "code": code,
            }
        raise AssertionError(tool)

    with patch("plugin.scripting.named_scripts.call_host_tool", side_effect=fake_rpc):
        res = sandbox_run(
            "import writeragent as wa\n"
            "result = wa.scripts['odd name'].ping()\n"
        )
    assert res.get("status") == "ok", res
    assert res.get("result") == "ok"


def _helpers_rpc(bodies: dict[str, str], calls: list[tuple[str, dict]] | None = None):
    def fake_rpc(tool: str, **kwargs):
        if calls is not None:
            calls.append((tool, kwargs))
        if tool == LIST_NAMED_PYTHON_SCRIPTS:
            return {"user": list(bodies.keys()), "document": []}
        if tool == GET_NAMED_PYTHON_SCRIPT:
            name = str(kwargs.get("name") or "Helpers")
            code = bodies[name]
            digest = script_body_hash(code)
            if kwargs.get("known_hash") == digest:
                return {"unchanged": True, "hash": digest, "name": name, "origin": "user"}
            return {
                "unchanged": False,
                "hash": digest,
                "name": name,
                "origin": "user",
                "code": code,
            }
        raise AssertionError(tool)

    return fake_rpc


def test_shared_session_picks_up_script_edit():
    from plugin.scripting.venv.venv_sandbox import reset_sandbox_session
    from tests.scripting.sandbox_support import sandbox_run

    bodies = {"Helpers": "def n():\n    return 1\n"}
    sid = "test-named-scripts-edit"
    try:
        with patch("plugin.scripting.named_scripts.call_host_tool", side_effect=_helpers_rpc(bodies)):
            r1 = sandbox_run(
                "import writeragent as wa\nresult = wa.scripts.Helpers.n()\n",
                session_id=sid,
            )
            assert r1.get("status") == "ok", r1
            assert r1.get("result") == 1
            bodies["Helpers"] = "def n():\n    return 2\n"
            r2 = sandbox_run(
                "import writeragent as wa\nresult = wa.scripts.Helpers.n()\n",
                session_id=sid,
            )
        assert r2.get("status") == "ok", r2
        assert r2.get("result") == 2
    finally:
        reset_sandbox_session(sid)


def test_shared_session_unchanged_sends_hash_not_body():
    from plugin.scripting.venv.venv_sandbox import reset_sandbox_session
    from tests.scripting.sandbox_support import sandbox_run

    bodies = {"Helpers": "def n():\n    return 1\n"}
    calls: list[tuple[str, dict]] = []
    sid = "test-named-scripts-hash"
    try:
        with patch("plugin.scripting.named_scripts.call_host_tool", side_effect=_helpers_rpc(bodies, calls)):
            sandbox_run(
                "import writeragent as wa\nresult = wa.scripts.Helpers.n()\n",
                session_id=sid,
            )
            calls.clear()
            res = sandbox_run(
                "import writeragent as wa\nresult = wa.scripts.Helpers.n()\n",
                session_id=sid,
            )
        assert res.get("status") == "ok", res
        gets = [c for c in calls if c[0] == GET_NAMED_PYTHON_SCRIPT]
        assert len(gets) == 1
        assert gets[0][1].get("known_hash") == script_body_hash(bodies["Helpers"])
    finally:
        reset_sandbox_session(sid)


def test_doc_hello_function_call():
    from tests.scripting.sandbox_support import sandbox_run

    code = "def hello():\n    return 'Hello, Keith'\n"

    def fake_rpc(tool: str, **kwargs):
        if tool == LIST_NAMED_PYTHON_SCRIPTS:
            return {"user": [], "document": ["hello_writeragent"]}
        if tool == GET_NAMED_PYTHON_SCRIPT:
            return {
                "unchanged": False,
                "hash": script_body_hash(code),
                "name": "hello_writeragent",
                "origin": "document",
                "code": code,
            }
        raise AssertionError(tool)

    with patch("plugin.scripting.named_scripts.call_host_tool", side_effect=fake_rpc):
        res = sandbox_run(
            "import writeragent as wa\n"
            "result = wa.doc.hello_writeragent.hello()\n"
        )
    assert res.get("status") == "ok", res
    assert res.get("result") == "Hello, Keith"


def test_script_library_uses_bound_executor_not_contextvar():
    """The timeout pool copies context; self._executor is fallback when ContextVar was never set."""
    from plugin.scripting.named_scripts import ScriptLibrary, _current_executor
    from plugin.scripting.venv.venv_sandbox import _new_executor

    code = "def hello():\n    return 'Hello, Keith'\n"
    exe = _new_executor(build_sandbox_policy())
    lib = ScriptLibrary(SCRIPT_ORIGIN_DOCUMENT, exe)

    def fake_rpc(tool: str, **kwargs):
        if tool == LIST_NAMED_PYTHON_SCRIPTS:
            return {"user": [], "document": ["hello_writeragent"]}
        if tool == GET_NAMED_PYTHON_SCRIPT:
            return {
                "unchanged": False,
                "hash": script_body_hash(code),
                "name": "hello_writeragent",
                "origin": "document",
                "code": code,
            }
        raise AssertionError(tool)

    token = _current_executor.set(None)
    try:
        with patch("plugin.scripting.named_scripts.call_host_tool", side_effect=fake_rpc):
            assert lib.hello_writeragent.hello() == "Hello, Keith"
    finally:
        _current_executor.reset(token)


def test_library_defs_do_not_leak_into_executor_custom_tools():
    from plugin.scripting.named_scripts import _eval_library
    from plugin.scripting.venv.venv_sandbox import _new_executor

    exe = _new_executor(build_sandbox_policy())
    exe.custom_tools["helper"] = lambda: 7
    ns = _eval_library(exe, "def added():\n    return helper()\n", "Helpers", "<wa.scripts.Test>")
    assert ns.added() == 7
    assert set(exe.custom_tools) == {"helper"}


def test_bind_keeps_each_executor_library():
    """A later bind must not retarget a library object another run still holds."""
    from plugin.scripting import writeragent_namespace as ns
    from plugin.scripting.named_scripts import ScriptLibrary, _current_executor, bind_named_scripts_executor
    from plugin.scripting.venv.venv_sandbox import _new_executor

    code = "def hello():\n    return 'from-a'\n"
    exe_a = _new_executor(build_sandbox_policy())
    exe_b = _new_executor(build_sandbox_policy())
    token = _current_executor.set(_current_executor.get())
    try:
        bind_named_scripts_executor(exe_a)
        lib_a = ns.doc
        assert isinstance(lib_a, ScriptLibrary)
        assert lib_a._executor is exe_a
        assert exe_a._named_doc_library is lib_a
        bind_named_scripts_executor(exe_b)
        assert ns.doc is exe_b._named_doc_library
        assert ns.doc is not lib_a
        assert lib_a._executor is exe_a
        _current_executor.set(None)

        def fake_rpc(tool: str, **kwargs):
            if tool == LIST_NAMED_PYTHON_SCRIPTS:
                return {"user": [], "document": ["hello_writeragent"]}
            if tool == GET_NAMED_PYTHON_SCRIPT:
                return {
                    "unchanged": False,
                    "hash": script_body_hash(code),
                    "name": "hello_writeragent",
                    "origin": "document",
                    "code": code,
                }
            raise AssertionError(tool)

        with patch("plugin.scripting.named_scripts.call_host_tool", side_effect=fake_rpc):
            assert lib_a.hello_writeragent.hello() == "from-a"
        assert ("document", "hello_writeragent") in exe_a._named_script_cache
        assert getattr(exe_b, "_named_script_cache", None) in (None, {})
    finally:
        _current_executor.reset(token)


def test_library_lookup_prefers_contextvar_executor():
    from plugin.scripting.named_scripts import ScriptLibrary, _current_executor
    from plugin.scripting.venv.venv_sandbox import _new_executor

    code = "def n():\n    return 'from-context'\n"
    exe_a = _new_executor(build_sandbox_policy())
    exe_b = _new_executor(build_sandbox_policy())
    lib = ScriptLibrary(SCRIPT_ORIGIN_USER, exe_a)
    token = _current_executor.set(exe_b)

    def fake_rpc(tool: str, **kwargs):
        if tool == LIST_NAMED_PYTHON_SCRIPTS:
            return {"user": ["Helpers"], "document": []}
        if tool == GET_NAMED_PYTHON_SCRIPT:
            return {
                "unchanged": False,
                "hash": script_body_hash(code),
                "name": "Helpers",
                "origin": "user",
                "code": code,
            }
        raise AssertionError(tool)

    try:
        with patch("plugin.scripting.named_scripts.call_host_tool", side_effect=fake_rpc):
            assert lib.Helpers.n() == "from-context"
        assert ("user", "Helpers") in exe_b._named_script_cache
        assert getattr(exe_a, "_named_script_cache", None) in (None, {})
    finally:
        _current_executor.reset(token)


def test_attach_binds_librepy_namespace_stub():
    from plugin.scripting import writeragent_namespace as ns
    from plugin.scripting.named_scripts import ScriptLibrary, attach_named_script_libraries
    from plugin.scripting.venv.venv_sandbox import _new_executor

    exe = _new_executor(build_sandbox_policy())
    attach_named_script_libraries(exe)
    assert isinstance(ns.scripts, ScriptLibrary)
    assert isinstance(ns.doc, ScriptLibrary)
    assert ns.doc._executor is exe


def test_attach_uses_writeragent_api_module_helper(monkeypatch):
    import sys

    from plugin.scripting import writeragent_api
    from plugin.scripting import writeragent_namespace as ns
    from plugin.scripting.named_scripts import ScriptLibrary, attach_named_script_libraries
    from plugin.scripting.venv.venv_sandbox import _new_executor

    monkeypatch.delitem(sys.modules, "writeragent", raising=False)
    exe = _new_executor(build_sandbox_policy())
    sentinel = object()
    writeragent_api.scripts = sentinel  # type: ignore[attr-defined]
    try:
        with patch("plugin.scripting.host_tool_call.writeragent_api_module", return_value=None):
            attach_named_script_libraries(exe)
        assert isinstance(ns.scripts, ScriptLibrary)
        assert writeragent_api.scripts is sentinel  # type: ignore[attr-defined]
    finally:
        if getattr(writeragent_api, "scripts", None) is sentinel:
            delattr(writeragent_api, "scripts")


def test_sandbox_import_writeragent_without_api_has_doc():
    """LibrePy: import writeragent is the namespace stub; libraries must still bind."""
    import importlib.util
    import sys

    from plugin.framework.uno_bootstrap import _WRITERAGENT_API, register_alias_importer
    from tests.scripting.sandbox_support import sandbox_run

    orig_find = importlib.util.find_spec

    def find_spec_no_api(name: str, package=None):
        if name == _WRITERAGENT_API:
            return None
        return orig_find(name, package)

    for key in list(sys.modules):
        if key == "writeragent" or key.startswith("writeragent."):
            del sys.modules[key]
    try:
        register_alias_importer()
        with patch("importlib.util.find_spec", side_effect=find_spec_no_api):
            res = sandbox_run(
                "import writeragent as wa\n"
                "result = bool(getattr(wa, 'doc', None) and getattr(wa, 'scripts', None))\n"
            )
        assert res.get("status") == "ok", res
        assert res.get("result") is True
    finally:
        for key in list(sys.modules):
            if key == "writeragent" or key.startswith("writeragent."):
                del sys.modules[key]


def test_rps_session_id_writer_is_document_keyed():
    from plugin.scripting import session_manager as sm

    doc_a = MagicMock()
    doc_a.getURL.return_value = "file:///a.odt"
    doc_b = MagicMock()
    doc_b.getURL.return_value = "file:///b.odt"
    with (
        patch.object(sm, "python_session_mode", return_value="shared"),
        patch.object(sm, "is_calc", return_value=False),
    ):
        sid_a = sm.rps_session_id(doc_a)
        sid_b = sm.rps_session_id(doc_b)
    assert sid_a == "rps:file:///a.odt"
    assert sid_b == "rps:file:///b.odt"
    assert sid_a != sid_b


def test_rps_session_id_isolated_is_none():
    from plugin.scripting import session_manager as sm

    doc = MagicMock()
    with patch.object(sm, "python_session_mode", return_value="isolated"):
        assert sm.rps_session_id(doc) is None


def test_host_rpc_named_script_blocked_when_tools_disabled():
    """Empty allowlist is =PY() recalc: do not read stored script source."""
    from plugin.scripting.host_rpc import TOOL_RPC_DISABLED, execute_tool, resolve_allowed_tools

    allowed = resolve_allowed_tools(TOOL_RPC_DISABLED)
    assert allowed == frozenset()

    def _must_not_read(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("named scripts must not be read during =PY()")

    with (
        patch("plugin.scripting.document_scripts.get_user_scripts", side_effect=_must_not_read),
        patch("plugin.framework.queue_executor.main.call", side_effect=_must_not_read),
    ):
        with pytest.raises(RuntimeError, match=r"=PY\(\)"):
            execute_tool(
                GET_NAMED_PYTHON_SCRIPT,
                {"name": "Helpers", "origin": "user"},
                allowed_tools=allowed,
            )
        with pytest.raises(RuntimeError, match=r"=PY\(\)"):
            execute_tool(LIST_NAMED_PYTHON_SCRIPTS, {}, allowed_tools=allowed)


def test_host_rpc_named_script_still_allowed_for_domain_allowlist():
    """A non-empty domain list does not include these names; wa.scripts still loads."""
    from plugin.scripting.host_rpc import execute_tool

    code = "def add(a, b):\n    return a + b\n"
    with (
        patch("plugin.scripting.document_scripts.get_user_scripts", return_value={"Helpers": code}),
        patch("plugin.scripting.document_scripts.get_document_scripts", return_value={}),
        patch("plugin.scripting.host_rpc.get_ctx", return_value=MagicMock()),
        patch("plugin.scripting.host_rpc.get_active_document", return_value=MagicMock()),
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn: fn()),
    ):
        out = execute_tool(
            GET_NAMED_PYTHON_SCRIPT,
            {"name": "Helpers", "origin": "user"},
            allowed_tools=frozenset({"apply_content"}),
        )
    assert out["code"] == code


def test_off_main_py_named_script_skips_main_thread_marshal():
    from plugin.scripting.host_rpc import execute_tool

    code = "def add(a, b):\n    return a + b\n"

    def _must_not_marshal(fn):
        raise AssertionError("main.call")

    with (
        patch("plugin.scripting.document_scripts.get_user_scripts", return_value={"Helpers": code}),
        patch("plugin.scripting.host_rpc.in_sync_host_dispatch", return_value=True),
        patch("plugin.framework.queue_executor.main.is_current", return_value=False),
        patch("plugin.framework.queue_executor.main.call", side_effect=_must_not_marshal),
    ):
        out = execute_tool(GET_NAMED_PYTHON_SCRIPT, {"name": "Helpers", "origin": "user"})
    assert out["code"] == code
    with (
        patch("plugin.scripting.document_scripts.get_user_scripts", return_value={"Helpers": code}),
        patch("plugin.scripting.host_rpc.in_sync_host_dispatch", return_value=True),
        patch("plugin.framework.queue_executor.main.is_current", return_value=False),
    ):
        with pytest.raises(RuntimeError, match="Document scripts"):
            execute_tool(GET_NAMED_PYTHON_SCRIPT, {"name": "Helpers", "origin": "document"})


def test_rpc_named_librepy_fallback_uses_exchange_tool_call():
    from plugin.scripting.host_tool_call import call_host_tool

    with (
        # COMPUTE_WORKER is set by importing compute_service.formula_worker;
        # force it off so this test does not depend on what ran earlier.
        patch.dict("os.environ", {"WRITERAGENT_IS_WORKER": "1", "WRITERAGENT_COMPUTE_WORKER": "0"}),
        patch("plugin.framework.ipc.exchange_tool_call", return_value={"body": "x"}) as mock_exchange,
    ):
        result = call_host_tool("get_named_python_script", name="Hello", missing=None)

    assert result == {"body": "x"}
    mock_exchange.assert_called_once_with("get_named_python_script", {"name": "Hello"})


def test_rpc_named_fails_closed_in_compute_worker():
    from plugin.scripting.host_tool_call import call_host_tool

    with (
        patch.dict("os.environ", {"WRITERAGENT_COMPUTE_WORKER": "1"}),
        patch("plugin.framework.ipc.exchange_tool_call") as mock_exchange,
    ):
        with pytest.raises(RuntimeError, match="compute service"):
            call_host_tool("get_named_python_script", name="Hello")
    mock_exchange.assert_not_called()


def test_extract_library_source_rejects_decorators():
    # Any decorator is rejected, not only a decorator that contains a call.
    with pytest.raises(ValueError, match="not library definitions"):
        extract_library_source("@wa.x()\ndef f():\n    pass\n")
    with pytest.raises(ValueError, match="not library definitions"):
        extract_library_source("@dec()\nclass C:\n    pass\n")
    with pytest.raises(ValueError, match="not library definitions"):
        extract_library_source("@staticmethod\ndef f():\n    pass\n")
    with pytest.raises(ValueError, match="not library definitions"):
        extract_library_source("@dec\ndef f():\n    pass\n")
    with pytest.raises(ValueError, match="not library definitions"):
        extract_library_source("@dec\nclass C:\n    pass\n")
    with pytest.raises(ValueError, match=r"not library definitions \(lines 2\)"):
        extract_library_source("class C:\n    @staticmethod\n    def f():\n        pass\n")


def test_extract_library_source_rejects_default_arg_calls():
    # Default and keyword-default values run at function definition time, so any Call
    # there would execute during library load. Reject defaults and kw_defaults that contain calls.
    with pytest.raises(ValueError, match="not library definitions"):
        extract_library_source("def f(x=wa.writer.read()):\n    pass\n")
    with pytest.raises(ValueError, match="not library definitions"):
        extract_library_source("async def f(*, x=wa.writer.read()):\n    pass\n")


def test_extract_library_source_rejects_annotation_calls():
    # Type annotations evaluate at definition time, so a call in an annotation runs
    # during library load. Reject parameter, return, and class annotations that contain calls.
    with pytest.raises(ValueError, match="not library definitions"):
        extract_library_source("def f(x: wa.read()) -> None:\n    pass\n")
    with pytest.raises(ValueError, match="not library definitions"):
        extract_library_source("def f() -> wa.read():\n    pass\n")


def test_extract_library_source_rejects_class_body_non_def_assign():
    # Class bodies run at class creation, so loose statements would execute during library load.
    # Only def methods, assignments, pass, or an initial docstring are allowed in class bodies.
    with pytest.raises(ValueError, match="not library definitions"):
        extract_library_source("class C:\n    print('side effect')\n")
    with pytest.raises(ValueError, match="not library definitions"):
        extract_library_source("class C:\n    for x in range(3):\n        pass\n")


def test_script_library_dir_and_contains():
    from types import SimpleNamespace

    from plugin.scripting.named_scripts import ScriptLibrary

    list_calls = 0

    def fake_rpc(tool: str, **kwargs):
        nonlocal list_calls
        if tool == LIST_NAMED_PYTHON_SCRIPTS:
            list_calls += 1
            return {"user": ["my_func", "other-script"], "document": []}
        return {}

    with patch("plugin.scripting.named_scripts.call_host_tool", side_effect=fake_rpc):
        lib = ScriptLibrary("user", SimpleNamespace())
        d = dir(lib)
        assert "my_func" in d
        assert "other_script" in d
        assert "my_func" in lib
        assert "other-script" in lib
        assert "nonexistent" not in lib
    assert list_calls == 1


def test_bind_and_reset_named_scripts_executor():
    # bind_named_scripts_executor returns a token that reset_named_scripts_executor must apply.
    # Without reset, the ContextVar leaks the executor into later tasks.
    from plugin.scripting.named_scripts import (
        _current_executor,
        bind_named_scripts_executor,
        reset_named_scripts_executor,
    )

    from types import SimpleNamespace

    sentinel_executor = SimpleNamespace()
    orig = _current_executor.get()
    token = bind_named_scripts_executor(sentinel_executor)
    assert _current_executor.get() is sentinel_executor
    reset_named_scripts_executor(token)
    assert _current_executor.get() is orig


def test_bind_does_not_leak_context_when_attach_fails(monkeypatch: pytest.MonkeyPatch):
    """A failed attach must not leave _current_executor set.

    bind sets the ContextVar before attach. The token is returned only on
    success, so a failed attach must not leave _current_executor set for
    _run_on_executor's finally to miss.
    """
    from types import SimpleNamespace

    from plugin.scripting.named_scripts import _current_executor, bind_named_scripts_executor

    def boom(executor: object) -> None:
        del executor
        raise RuntimeError("attach failed")

    monkeypatch.setattr("plugin.scripting.named_scripts.attach_named_script_libraries", boom)
    orig = _current_executor.get()
    with pytest.raises(RuntimeError, match="attach failed"):
        bind_named_scripts_executor(SimpleNamespace())
    assert _current_executor.get() is orig


def test_extract_library_source_rejects_async_def():
    with pytest.raises(ValueError, match=r"lines 1"):
        extract_library_source("async def f():\n    return 1\n")
    with pytest.raises(ValueError, match=r"lines 2"):
        extract_library_source("class C:\n    async def f(self):\n        return 1\n")


def test_extract_library_source_class_docstring_is_first_statement_only():
    src1 = extract_library_source('class C:\n    "doc"\n    x = 1\n')
    assert "doc" in src1
    assert "x = 1" in src1
    with pytest.raises(ValueError, match=r"lines 3"):
        extract_library_source('class C:\n    x = 1\n    "later"\n')
    with pytest.raises(ValueError, match=r"lines 3"):
        extract_library_source('class C:\n    "doc"\n    "later"\n')
    src2 = extract_library_source("class C:\n    x: int\n")
    assert "x: int" in src2


def test_extract_library_source_rejects_bare_module_annotation():
    with pytest.raises(ValueError, match=r"lines 1"):
        extract_library_source("x: int\n")
    src = extract_library_source("x: int = 1\n")
    assert "x" in src
    with pytest.raises(ValueError, match="not library definitions"):
        extract_library_source("x: wa.read() = 1\n")
    with pytest.raises(ValueError, match="not library definitions"):
        extract_library_source("obj.x: int = 1\n")
    with pytest.raises(ValueError, match=r"lines 2"):
        extract_library_source("class C:\n    x: wa.read()\n")


def test_extract_library_source_keeps_name_unpack():
    assert "a, b" in extract_library_source("a, b = 1, 2\n")
    assert "a, *rest" in extract_library_source("a, *rest = xs\n")
    assert "a, (b, c)" in extract_library_source("a, (b, c) = xs\n")
    assert "[a, b]" in extract_library_source("[a, b] = xs\n")

    with pytest.raises(ValueError, match="not library definitions"):
        extract_library_source("a, *b.c = xs\n")
    with pytest.raises(ValueError, match="not library definitions"):
        extract_library_source("obj.x = 1\n")
    with pytest.raises(ValueError, match="not library definitions"):
        extract_library_source("a = (b := 1)\n")
    with pytest.raises(ValueError, match=r"lines 2"):
        extract_library_source("class C:\n    a, b = 1, 2\n")
    with pytest.raises(ValueError, match=r"lines 2"):
        extract_library_source("class C:\n    data[0] = 1\n")


def test_extract_library_source_rejects_nested_class():
    with pytest.raises(ValueError, match=r"lines 2"):
        extract_library_source("class C:\n    class Inner:\n        pass\n")


def test_extract_library_source_empty_expression_library_is_an_error():
    with pytest.raises(ValueError, match=r"lines 1"):
        extract_library_source("print('x')\n")
    with pytest.raises(ValueError, match=r"lines 1"):
        extract_library_source("wa.writer.apply_content(content=['x'], target='end')\n")
    assert extract_library_source("pass\n") == ""
    assert extract_library_source("") == ""
    assert extract_library_source("# c\n") == ""


def test_extract_library_source_wraps_parse_failures():
    with patch("plugin.scripting.named_scripts.ast.parse", side_effect=RecursionError("deep")):
        with pytest.raises(ValueError, match="deeply nested"):
            extract_library_source("def f():\n    pass\n")

    with patch("plugin.scripting.named_scripts.ast.parse", side_effect=ValueError("null bytes")):
        with pytest.raises(ValueError, match="not valid Python"):
            extract_library_source("def f():\n    pass\n")

    with patch("plugin.scripting.named_scripts.ast.unparse", side_effect=RecursionError("deep")):
        with pytest.raises(ValueError, match="deeply nested"):
            extract_library_source("def f():\n    pass\n")


def test_eval_library_binds_unpack_and_class_docstring():
    from plugin.contrib.smolagents.local_python_executor import InterpreterError
    from plugin.scripting.named_scripts import _eval_library
    from plugin.scripting.venv.venv_sandbox import _new_executor

    exe = _new_executor(build_sandbox_policy())
    ns1 = _eval_library(exe, "a, b = 1, 2\ndef add(x):\n    return x + a + b\n", "Test1", "<wa.scripts.Test>")
    assert ns1.a == 1
    assert ns1.b == 2
    assert ns1.add(3) == 6

    ns2 = _eval_library(exe, "a, *rest = (1, 2, 3)\n", "Test2", "<wa.scripts.Test>")
    assert ns2.a == 1
    assert ns2.rest == [2, 3]

    ns3 = _eval_library(
        exe,
        'class Box:\n    "doc"\n    n = 1\n    def area(self):\n        return self.n\n',
        "Test3",
        "<wa.scripts.Test>",
    )
    assert ns3.Box.__doc__ == "doc"
    assert ns3.Box().area() == 1

    try:
        _eval_library(exe, "@staticmethod\ndef f():\n    pass\n", "Test4", "<wa.scripts.Test>")
        raise AssertionError("expected ValueError")
    except ValueError:
        pass
    except InterpreterError:
        raise AssertionError("expected ValueError, not InterpreterError")


def test_eval_library_rejects_class_target_call():
    from plugin.contrib.smolagents.local_python_executor import InterpreterError
    from plugin.scripting.named_scripts import _eval_library
    from plugin.scripting.venv.venv_sandbox import _new_executor

    exe = _new_executor(build_sandbox_policy())
    code = (
        "def make():\n"
        "    return object()\n"
        "class C:\n"
        "    make().x = 1\n"
    )
    try:
        _eval_library(exe, code, "TestTargetCall", "<wa.scripts.Test>")
        raise AssertionError("expected ValueError")
    except ValueError as exc:
        assert "lines 4" in str(exc)
    except InterpreterError:
        raise AssertionError("expected ValueError, not InterpreterError")


def test_shared_session_namespace_mutation_persists():
    from plugin.scripting.venv.venv_sandbox import reset_sandbox_session
    from tests.scripting.sandbox_support import sandbox_run

    bodies = {"Helpers": "def n():\n    return 1\n"}
    sid = "test-named-scripts-mutation"
    try:
        with patch("plugin.scripting.named_scripts.call_host_tool", side_effect=_helpers_rpc(bodies)):
            r1 = sandbox_run(
                "import writeragent as wa\nwa.scripts.Helpers.n = lambda: 9\nresult = wa.scripts.Helpers.n()\n",
                session_id=sid,
            )
            assert r1.get("status") == "ok", r1
            assert r1.get("result") == 9
            r2 = sandbox_run(
                "import writeragent as wa\nresult = wa.scripts.Helpers.n()\n",
                session_id=sid,
            )
        assert r2.get("status") == "ok", r2
        assert r2.get("result") == 9
    finally:
        reset_sandbox_session(sid)


def test_named_script_tool_reads_document_scripts_only_when_needed():
    from plugin.scripting.host_rpc import _dispatch_named_script, execute_tool

    allowed = frozenset({"apply_content"})
    code = "def n():\n    return 1\n"

    def _fail_ctx():
        raise AssertionError("get_ctx should not be called")

    def _fail_user():
        raise AssertionError("get_user_scripts should not be called")

    # User origin and missing origin key
    with (
        patch("plugin.scripting.document_scripts.get_user_scripts", return_value={"Helpers": code}),
        patch("plugin.scripting.host_rpc.get_ctx", side_effect=_fail_ctx),
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn: fn()),
    ):
        out1 = execute_tool(
            GET_NAMED_PYTHON_SCRIPT,
            {"name": "Helpers", "origin": "user"},
            allowed_tools=allowed,
        )
        assert out1["code"] == code

        out2 = execute_tool(
            GET_NAMED_PYTHON_SCRIPT,
            {"name": "Helpers"},
            allowed_tools=allowed,
        )
        assert out2["code"] == code

    # Origin "nope"
    with (
        patch("plugin.scripting.document_scripts.get_user_scripts", side_effect=_fail_user),
        patch("plugin.scripting.host_rpc.get_ctx", side_effect=_fail_ctx),
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn: fn()),
    ):
        with pytest.raises(RuntimeError, match="Unknown named-script origin 'nope'"):
            execute_tool(
                GET_NAMED_PYTHON_SCRIPT,
                {"name": "Helpers", "origin": "nope"},
                allowed_tools=allowed,
            )

    # Origin "document"
    mock_ctx = MagicMock()
    sentinel_doc = object()
    with (
        patch("plugin.scripting.document_scripts.get_user_scripts", return_value={}),
        patch("plugin.scripting.host_rpc.get_ctx", return_value=mock_ctx),
        patch("plugin.scripting.session_manager.document_for_script_session", return_value=sentinel_doc),
        patch("plugin.scripting.document_scripts.get_document_scripts", return_value={"Cover": code}) as mock_get_doc,
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn: fn()),
    ):
        out_doc = execute_tool(
            GET_NAMED_PYTHON_SCRIPT,
            {"name": "Cover", "origin": "document"},
            allowed_tools=allowed,
        )
        assert out_doc["code"] == code
        mock_get_doc.assert_called_once_with(sentinel_doc)

    # LIST_NAMED_PYTHON_SCRIPTS
    with (
        patch("plugin.scripting.document_scripts.get_user_scripts", return_value={"Helpers": code}),
        patch("plugin.scripting.host_rpc.get_ctx", return_value=mock_ctx),
        patch("plugin.scripting.session_manager.document_for_script_session", return_value=sentinel_doc),
        patch("plugin.scripting.document_scripts.get_document_scripts", return_value={"Cover": code}) as mock_get_doc,
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn: fn()),
    ):
        out_list = execute_tool(
            LIST_NAMED_PYTHON_SCRIPTS,
            {},
            allowed_tools=allowed,
        )
        assert "Helpers" in out_list["user"]
        assert "Cover" in out_list["document"]
        mock_get_doc.assert_called_once_with(sentinel_doc)

    # Direct _dispatch_named_script("not-a-tool", {})
    with pytest.raises(RuntimeError, match="Unknown named-script tool"):
        _dispatch_named_script("not-a-tool", {})


def test_library_frames_carry_library_label():
    from tests.scripting.sandbox_support import sandbox_run

    with patch(
        "plugin.scripting.named_scripts.call_host_tool",
        side_effect=_helpers_rpc({"Helpers": "def bad(v):\n    return 1 / v\n"}),
    ):
        res = sandbox_run("import writeragent as wa\nresult = wa.scripts.Helpers.bad(0)\n")
    assert res["status"] == "error"
    assert 'File "<wa.scripts.Helpers>", line 2, in bad' in res.get("user_traceback", "")


def test_shared_library_calls_helper_redefined_in_later_cell(fresh_sandbox_sessions):
    from tests.scripting.sandbox_support import sandbox_run

    sid = "calc:redef-helper"
    with patch(
        "plugin.scripting.named_scripts.call_host_tool",
        side_effect=_helpers_rpc({"Lib": "def f():\n    return helper()\n"}),
    ):
        c1 = sandbox_run("def helper(): return 1\n", session_id=sid)
        assert c1.get("status") == "ok", c1

        c2 = sandbox_run("import writeragent as wa\nresult = wa.scripts.Lib.f()\n", session_id=sid)
        assert c2.get("status") == "ok", c2
        assert c2.get("result") == 1

        c3 = sandbox_run("def helper(): return 2\n", session_id=sid)
        assert c3.get("status") == "ok", c3

        c4 = sandbox_run("result = wa.scripts.Lib.f()\n", session_id=sid)
        assert c4.get("status") == "ok", c4
        assert c4.get("result") == 2


def test_libraries_unbound_after_run():
    from plugin.scripting import writeragent_api, writeragent_namespace
    from tests.scripting.sandbox_support import sandbox_run

    res = sandbox_run("import writeragent as wa\nresult = repr(wa.scripts)\n")
    assert res.get("status") == "ok", res
    assert res.get("result") == "ScriptLibrary(origin='user')"

    with pytest.raises(AttributeError, match="only available while a Python script is running"):
        _ = writeragent_namespace.scripts
    assert "scripts" not in vars(writeragent_api)
    assert "doc" not in vars(writeragent_api)
