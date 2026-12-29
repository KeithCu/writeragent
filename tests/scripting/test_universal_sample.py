from unittest.mock import patch

import pytest


@pytest.fixture
def wa_module(alias_import_state):
    from plugin.framework.uno_bootstrap import register_alias_importer

    register_alias_importer()
    import writeragent as wa

    return wa


def test_get_active_document_type_writer(wa_module):
    with patch("writeragent.call_host_tool") as mock_rpc:
        mock_rpc.return_value = {
            "documents": [
                {"is_active": False, "doc_type": "calc"},
                {"is_active": True, "doc_type": "writer"}
            ]
        }
        doc_type = wa_module.get_active_document_type()
        assert doc_type == "writer"
        mock_rpc.assert_called_once_with("document_list_open")

def test_get_active_document_type_calc(wa_module):
    with patch("writeragent.call_host_tool") as mock_rpc:
        mock_rpc.return_value = {
            "documents": [
                {"is_active": True, "doc_type": "calc"},
                {"is_active": False, "doc_type": "writer"}
            ]
        }
        doc_type = wa_module.get_active_document_type()
        assert doc_type == "calc"

def test_get_active_document_type_unknown(wa_module):
    with patch("writeragent.call_host_tool") as mock_rpc:
        mock_rpc.return_value = {
            "documents": []
        }
        doc_type = wa_module.get_active_document_type()
        assert doc_type == "unknown"

def test_get_active_document_type_propagates_rpc_error(wa_module):
    with patch("writeragent.call_host_tool", side_effect=RuntimeError("pipe closed")):
        try:
            wa_module.get_active_document_type()
        except RuntimeError as exc:
            assert "pipe closed" in str(exc)
        else:
            raise AssertionError("RPC failure was swallowed")


@pytest.mark.parametrize("doc_type", ["writer", "calc"])
def test_universal_sample_dispatches_by_doc_type(wa_module, doc_type):
    with (
        patch("writeragent.get_active_document_type", return_value=doc_type),
        patch.object(wa_module.writer, "apply_content", return_value={}) as mock_apply,
        patch.object(wa_module.calc, "insert_html", return_value={}) as mock_insert,
        patch.object(wa_module.shape, "upsert", return_value={}) as mock_upsert,
    ):
        from plugin.framework.config_schema import _DEFAULT_PYTHON_SCRIPTS

        exec(_DEFAULT_PYTHON_SCRIPTS["Universal Sample"], {"__name__": "__main__"})

    if doc_type == "writer":
        mock_apply.assert_called_once()
        mock_insert.assert_not_called()
    else:
        mock_insert.assert_called_once()
        mock_apply.assert_not_called()
    mock_upsert.assert_called_once()


def test_config_injects_universal_sample():
    from plugin.framework.config_schema import validate

    config = validate({"saved_python_scripts": {"Hello WriterAgent": "result = 1"}})
    assert "Universal Sample" in config["saved_python_scripts"]


def test_config_migrates_old_universal_sample():
    from plugin.framework.config_schema import validate, _DEFAULT_PYTHON_SCRIPTS

    old_code = 'wa.calc.insert_cell_html(cell_address="A1", html="hi")\nwa.shape.upsert_shape(action="create")'
    config = validate({"saved_python_scripts": {"Universal Sample": old_code}})
    migrated = config["saved_python_scripts"]["Universal Sample"]
    assert migrated == _DEFAULT_PYTHON_SCRIPTS["Universal Sample"]
    assert "Hello from Python SDK" not in migrated
    assert "cell_address=" not in migrated


def test_config_migrates_function_wrapped_universal_sample():
    from plugin.framework.config_schema import validate, _DEFAULT_PYTHON_SCRIPTS

    old_wrapped = 'import writeragent as wa\n\ndef run():\n    print("x")\n\nif __name__ == "__main__":\n    run()'
    config = validate({"saved_python_scripts": {"Universal Sample": old_wrapped}})
    assert config["saved_python_scripts"]["Universal Sample"] == _DEFAULT_PYTHON_SCRIPTS["Universal Sample"]
    assert "def run()" not in config["saved_python_scripts"]["Universal Sample"]


def test_config_keeps_user_edited_universal_sample():
    from plugin.framework.config_schema import validate

    custom = 'print("my own script")\nwa.shape.upsert(action="create")'
    config = validate({"saved_python_scripts": {"Universal Sample": custom}})
    assert config["saved_python_scripts"]["Universal Sample"] == custom


def test_librepy_universal_sample_runs_in_plain_python_without_numpy():
    from plugin.framework.config_schema import _LIBREPY_UNIVERSAL_SAMPLE

    namespace: dict = {"__name__": "__main__"}
    exec(_LIBREPY_UNIVERSAL_SAMPLE, namespace)
    result = namespace["result"]
    assert result[0] == ["n", "square"]
    assert result[1:] == [[n, n * n] for n in range(1, 6)]
    assert "numpy" not in _LIBREPY_UNIVERSAL_SAMPLE
    assert "writeragent" not in _LIBREPY_UNIVERSAL_SAMPLE


def test_librepy_first_start_scripts_call_nothing_librepy_lacks(monkeypatch):
    from plugin.framework import config_schema

    monkeypatch.setattr(config_schema, "_librepy_bundle", lambda: True)
    scripts = config_schema.resolve_default("saved_python_scripts")
    injected = config_schema.validate({"saved_python_scripts": {"Hello WriterAgent": "result = 1"}})
    assert injected["saved_python_scripts"]["Universal Sample"] == scripts["Universal Sample"]
    blocked = (
        "get_active_document_type",
        "apply_content",
        "insert_html",
        "wa.writer",
        "wa.calc",
        "wa.shape",
        "import writeragent",
        "sp.",
        "sympy",
        "WriterAgent",
    )
    assert "Hello LibrePy" in scripts
    assert "Hello WriterAgent" not in scripts
    for name, code in scripts.items():
        for token in blocked:
            assert token not in code, f"{name} calls {token}, which LibrePy lacks"
        exec(code, {"__name__": "__main__"})


def test_librepy_migrates_unedited_writeragent_universal_sample(monkeypatch):
    from plugin.framework import config_schema

    monkeypatch.setattr(config_schema, "_librepy_bundle", lambda: True)
    writeragent_sample = config_schema._DEFAULT_PYTHON_SCRIPTS["Universal Sample"]
    config = config_schema.validate({"saved_python_scripts": {"Universal Sample": writeragent_sample}})
    assert config["saved_python_scripts"]["Universal Sample"] == config_schema._LIBREPY_UNIVERSAL_SAMPLE


def test_librepy_keeps_user_edited_universal_sample(monkeypatch):
    from plugin.framework import config_schema

    monkeypatch.setattr(config_schema, "_librepy_bundle", lambda: True)
    custom = 'print("my own script")'
    config = config_schema.validate({"saved_python_scripts": {"Universal Sample": custom}})
    assert config["saved_python_scripts"]["Universal Sample"] == custom


def test_writeragent_replaces_unedited_librepy_universal_sample():
    from plugin.framework.config_schema import (
        validate,
        _DEFAULT_PYTHON_SCRIPTS,
        _LIBREPY_UNIVERSAL_SAMPLE,
    )

    config = validate({"saved_python_scripts": {"Universal Sample": _LIBREPY_UNIVERSAL_SAMPLE}})
    assert config["saved_python_scripts"]["Universal Sample"] == _DEFAULT_PYTHON_SCRIPTS["Universal Sample"]
