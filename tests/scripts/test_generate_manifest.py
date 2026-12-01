# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for manifest discovery, validation, and topological sorting."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = _REPO_ROOT / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from generate_manifest import find_modules, generate_manifest_py, validate_modules
from manifest_common import write_if_changed
from manifest_registry import (
    collect_menu_titles,
    generate_settings_dialog_tabs,
    patch_addons_xcu_titles,
    patch_description_xml,
)
from plugin.framework.errors import ConfigError
from plugin.framework.module_graph import topo_sort

_PLUGIN_DIR = _REPO_ROOT / "plugin"


def test_filters_declared_name_and_path_name():
    # Matches declared name ("core") and path-derived name ("framework")
    mods_core = [m["name"] for m in find_modules(str(_PLUGIN_DIR), ["core"])]
    mods_fw = [m["name"] for m in find_modules(str(_PLUGIN_DIR), ["framework"])]
    assert mods_core == ["core"]
    assert mods_fw == ["core"]

    # Matches declared name ("agent_backend") and path-derived name ("acp")
    mods_ab = [m["name"] for m in find_modules(str(_PLUGIN_DIR), ["agent_backend"])]
    mods_acp = [m["name"] for m in find_modules(str(_PLUGIN_DIR), ["acp"])]
    assert mods_ab == ["agent_backend"]
    assert mods_acp == ["agent_backend"]


def test_filter_core_plus_mcp_includes_core():
    mods = [m["name"] for m in find_modules(str(_PLUGIN_DIR), ["core", "mcp"])]
    assert mods == ["core", "mcp"]


def test_filter_unknown_token_fails():
    with pytest.raises(ValueError, match="Unknown module filter token: 'unknown_token'"):
        find_modules(str(_PLUGIN_DIR), ["unknown_token"])

    with pytest.raises(ValueError, match="Unknown module filter token: 'unknown_token'"):
        find_modules(str(_PLUGIN_DIR), ["core", "unknown_token"])


def test_filter_scripting_plus_vision_returns_those_two():
    mods = [m["name"] for m in find_modules(str(_PLUGIN_DIR), ["scripting", "vision"])]
    assert mods == ["scripting", "vision"]


def test_skipped_directories_ignored(tmp_path):
    # Setup dummy tree with skipped dirs and valid dir
    for skip in ("lib", "contrib", "tests", "__pycache__", ".hidden"):
        d = tmp_path / skip / "sub"
        d.mkdir(parents=True)
        (d / "module.yaml").write_text("name: should_be_skipped\n", encoding="utf-8")

    valid_dir = tmp_path / "valid"
    valid_dir.mkdir(parents=True)
    (valid_dir / "module.yaml").write_text("name: valid\n", encoding="utf-8")

    manifests = find_modules(str(tmp_path))
    names = [m["name"] for m in manifests]
    assert names == ["valid"]


def test_find_modules_records_package_separate_from_name(tmp_path):
    pkg_dir = tmp_path / "foo_pkg"
    pkg_dir.mkdir()
    (pkg_dir / "module.yaml").write_text("name: foo\n", encoding="utf-8")

    manifests = find_modules(str(tmp_path), project_root=str(tmp_path))
    assert len(manifests) == 1
    assert manifests[0]["name"] == "foo"
    assert manifests[0]["package"] == "foo_pkg"


def test_validation_duplicate_module_name():
    modules = [
        {"name": "foo", "_yaml_path": "path/a/module.yaml"},
        {"name": "foo", "_yaml_path": "path/b/module.yaml"},
    ]
    with pytest.raises(ValueError, match="path/b/module.yaml: name: duplicate module name 'foo'"):
        validate_modules(modules)


def test_validation_duplicate_provides_services():
    modules = [
        {"name": "a", "provides_services": ["svc_x"], "_yaml_path": "a/module.yaml"},
        {"name": "b", "provides_services": ["svc_x"], "_yaml_path": "b/module.yaml"},
    ]
    with pytest.raises(ValueError, match="b/module.yaml: provides_services: duplicate service 'svc_x'"):
        validate_modules(modules)


def test_validation_unresolved_requires():
    modules = [
        {"name": "a", "requires": ["missing_dep"], "_yaml_path": "a/module.yaml"},
    ]
    with pytest.raises(ValueError, match="a/module.yaml: requires: unresolved requirement 'missing_dep'"):
        validate_modules(modules)


def test_validation_bad_widget():
    modules = [
        {
            "name": "a",
            "config": {"field_x": {"widget": "slider_unknown", "type": "int"}},
            "_yaml_path": "a/module.yaml",
        }
    ]
    with pytest.raises(ValueError, match="a/module.yaml: config.field_x.widget: invalid widget 'slider_unknown'"):
        validate_modules(modules)


def test_validation_select_missing_options():
    modules = [
        {
            "name": "a",
            "config": {"field_s": {"widget": "select", "type": "string"}},
            "_yaml_path": "a/module.yaml",
        }
    ]
    with pytest.raises(ValueError, match="a/module.yaml: config.field_s.options: widget select requires options"):
        validate_modules(modules)


def test_validation_combo_without_options_allowed():
    modules = [
        {
            "name": "a",
            "config": {"field_c": {"widget": "combo", "type": "string"}},
            "_yaml_path": "a/module.yaml",
        }
    ]
    # Combo options are filled at runtime by options_provider, so the select-requires-options rule
    # (scripts/generate_manifest.py:117) must not apply.
    validate_modules(modules)


def test_validation_inverted_min_max():
    modules = [
        {
            "name": "a",
            "config": {"field_n": {"widget": "number", "type": "int", "min": 10, "max": 2}},
            "_yaml_path": "a/module.yaml",
        }
    ]
    with pytest.raises(ValueError, match=r"a/module.yaml: config.field_n.min: min 10 > max 2"):
        validate_modules(modules)


@pytest.mark.parametrize(
    "stype, default_val",
    [
        ("int", True),
        ("int", "10"),
        ("float", True),
        ("float", "1.5"),
        ("bool", "true"),
        ("bool", 1),
        ("boolean", 0),
    ],
)
def test_validation_bad_default_type(stype, default_val):
    modules = [
        {
            "name": "a",
            "config": {"field_t": {"type": stype, "default": default_val}},
            "_yaml_path": "a/module.yaml",
        }
    ]
    with pytest.raises(ValueError, match=r"a/module.yaml: config.field_t.default"):
        validate_modules(modules)


def test_validation_missing_icon(tmp_path):
    modules = [
        {
            "name": "a",
            "actions": {"act": {"icon": "nonexistent_icon_123"}},
            "_yaml_path": "a/module.yaml",
        }
    ]
    with pytest.raises(ValueError, match="actions.act.icon: icon file not found"):
        validate_modules(modules, project_root=str(tmp_path))


def test_validation_config_inline_empty_or_non_string():
    modules = [
        {"name": "a", "config_inline": "", "_yaml_path": "a/module.yaml"},
    ]
    with pytest.raises(ValueError, match="a/module.yaml: config_inline: must be a non-empty string"):
        validate_modules(modules)


def test_validation_config_inline_self():
    modules = [
        {"name": "a", "config_inline": "a", "_yaml_path": "a/module.yaml"},
    ]
    with pytest.raises(ValueError, match="a/module.yaml: config_inline: cannot inline into self 'a'"):
        validate_modules(modules)


def test_validation_config_inline_unknown_target():
    modules = [
        {"name": "a", "config_inline": "missing", "_yaml_path": "a/module.yaml"},
    ]
    with pytest.raises(ValueError, match="a/module.yaml: config_inline: unknown target module 'missing'"):
        validate_modules(modules)


def test_validation_config_inline_chained_target():
    modules = [
        {"name": "a", "config_inline": "b", "_yaml_path": "a/module.yaml"},
        {"name": "b", "config_inline": "c", "_yaml_path": "b/module.yaml"},
        {"name": "c", "_yaml_path": "c/module.yaml"},
    ]
    with pytest.raises(ValueError, match="a/module.yaml: config_inline: target module 'b' cannot itself set config_inline"):
        validate_modules(modules)


def test_validation_config_dialog_not_dict():
    modules = [
        {"name": "a", "config_dialog": "invalid", "_yaml_path": "a/module.yaml"},
    ]
    with pytest.raises(ValueError, match="a/module.yaml: config_dialog: must be a dict"):
        validate_modules(modules)


def test_validation_config_dialog_invalid_id():
    modules = [
        {"name": "a", "config_dialog": {"id": "123Bad-Id"}, "_yaml_path": "a/module.yaml"},
    ]
    with pytest.raises(ValueError, match=r"a/module.yaml: config_dialog.id: invalid dialog id '123Bad-Id'"):
        validate_modules(modules)


def test_validation_config_dialog_empty_buttons():
    modules = [
        {"name": "a", "config_dialog": {"buttons": []}, "_yaml_path": "a/module.yaml"},
    ]
    with pytest.raises(ValueError, match="a/module.yaml: config_dialog.buttons: must be a non-empty list"):
        validate_modules(modules)


def test_validation_config_dialog_invalid_button():
    modules = [
        {"name": "a", "config_dialog": {"buttons": ["apply", "reset"]}, "_yaml_path": "a/module.yaml"},
    ]
    with pytest.raises(ValueError, match="a/module.yaml: config_dialog.buttons: invalid button 'reset'"):
        validate_modules(modules)


def test_validation_config_dialog_preview_button_requires_preview_pane():
    with pytest.raises(ValueError, match="config_dialog: the preview button and preview pane go together"):
        validate_modules([{"name": "a", "config_dialog": {"buttons": ["preview", "ok"]}, "_yaml_path": "a/module.yaml"}])
    with pytest.raises(ValueError, match="config_dialog: the preview button and preview pane go together"):
        validate_modules([{"name": "a", "config_dialog": {"preview": {"height": 100}}, "_yaml_path": "a/module.yaml"}])
    validate_modules([{"name": "a", "config_dialog": {"buttons": ["run", "ok"]}, "_yaml_path": "a/module.yaml"}])


@pytest.mark.parametrize("bad_height", [0, -10, True, "100", None])
def test_validation_config_dialog_preview_height_positive(bad_height):
    modules = [
        {"name": "a", "config_dialog": {"buttons": ["preview", "ok"], "preview": {"height": bad_height}}, "_yaml_path": "a/module.yaml"},
    ]
    with pytest.raises(ValueError, match="config_dialog.preview.height: must be a positive integer"):
        validate_modules(modules)


@pytest.mark.parametrize(
    "bad_key",
    ["__module__", "btn_run", "btn_preview", "btn_apply", "btn_ok", "btn_close", "btn_tab_general"],
)
def test_validation_reserved_config_key_name(bad_key):
    modules = [
        {"name": "a", "config": {bad_key: {"type": "string"}}, "_yaml_path": "a/module.yaml"},
    ]
    with pytest.raises(ValueError, match=rf"a/module.yaml: config\.{bad_key}: reserved config key name '{bad_key}'"):
        validate_modules(modules)



def test_topo_sort_cycle_fails():
    modules = [
        {"name": "a", "requires": ["b"]},
        {"name": "b", "requires": ["a"]},
    ]
    with pytest.raises(ConfigError, match="Cyclic module requires graph"):
        topo_sort(modules)


def test_topo_sort_real_modules_puts_core_first_and_providers_before_users():
    manifests = find_modules(str(_PLUGIN_DIR))
    manifests.sort(key=lambda m: m["name"])
    ordered = topo_sort(manifests)
    pos = {m["name"]: i for i, m in enumerate(ordered)}
    provides = {svc: m["name"] for m in manifests for svc in m.get("provides_services", [])}
    assert ordered[0]["name"] == "core"
    assert sorted(pos) == sorted(m["name"] for m in manifests)
    for m in manifests:
        for req in m.get("requires", []):
            provider = provides.get(req, req)
            if provider in pos and provider != m["name"]:
                assert pos[provider] < pos[m["name"]], (provider, m["name"])


def test_topo_sort_independent_modules_preserves_input_order():
    pair1 = [{"name": "beta"}, {"name": "alpha"}]
    assert [m["name"] for m in topo_sort(pair1)] == ["beta", "alpha"]

    pair2 = [{"name": "alpha"}, {"name": "beta"}]
    assert [m["name"] for m in topo_sort(pair2)] == ["alpha", "beta"]


def test_generate_manifest_py_roundtrip_literals(tmp_path):
    out = tmp_path / "_manifest.py"
    modules = [
        {
            "name": "sample",
            "title": "Title with Unicode: 日本語 and quotes: \"hello\"",
            "requires": [],
            "provides_services": [],
            "config": {
                "flag": {"type": "boolean", "default": True},
                "null_val": {"type": "string", "default": None},
                "text_val": {"type": "string", "default": 'Escaped "quotes" and \'single\''},
                "unicode_val": {"type": "string", "default": "Привет мир"},
            },
            "actions": {"act": {"icon": "sample"}},
        }
    ]
    generate_manifest_py(modules, str(out))
    text = out.read_text(encoding="utf-8")
    tree = ast.parse(text)
    # Find MODULES assignment
    modules_node = None
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for t in stmt.targets:
                if isinstance(t, ast.Name) and t.id == "MODULES":
                    modules_node = stmt.value
    assert modules_node is not None
    loaded_modules = ast.literal_eval(modules_node)
    assert len(loaded_modules) == 1
    mod = loaded_modules[0]
    assert mod["name"] == "sample"
    assert mod["title"] == 'Title with Unicode: 日本語 and quotes: "hello"'
    assert mod["config"]["flag"]["default"] is True
    assert mod["config"]["null_val"]["default"] is None
    assert mod["config"]["text_val"]["default"] == 'Escaped "quotes" and \'single\''
    assert mod["config"]["unicode_val"]["default"] == "Привет мир"


def test_generate_manifest_py_rejects_non_finite_float(tmp_path):
    out = tmp_path / "_manifest.py"
    modules = [
        {
            "name": "bad_nan",
            "config": {"val": {"type": "float", "default": float("nan")}},
        }
    ]
    with pytest.raises(ValueError, match="Non-finite float"):
        generate_manifest_py(modules, str(out))


def test_generate_manifest_py_emits_only_modules_table(tmp_path):
    out = tmp_path / "_manifest.py"
    manifests = find_modules(str(_PLUGIN_DIR))
    generate_manifest_py(manifests, str(out))
    source = out.read_text(encoding="utf-8")
    code = compile(source, str(out), "exec")
    ns: dict[str, object] = {}
    exec(code, ns)
    assert "MODULES" in ns
    assert isinstance(ns["MODULES"], list)
    for mod in ns["MODULES"]:
        assert isinstance(mod, dict)
        assert "actions" not in mod
        assert "action_icons" in mod
        assert "action_titles" in mod


def test_generate_manifest_py_emits_action_titles_with_n_gettext(tmp_path):
    out = tmp_path / "_manifest.py"
    modules = [
        {
            "name": "sample",
            "actions": {
                "do_thing": {"title": "Do Thing", "icon": "icon.png"},
            },
        }
    ]
    generate_manifest_py(modules, str(out))
    source = out.read_text(encoding="utf-8")
    assert 'N_("Do Thing")' in source
    code = compile(source, str(out), "exec")
    ns: dict[str, object] = {}
    exec(code, ns)
    sample_mod = next(m for m in ns["MODULES"] if isinstance(m, dict) and m.get("name") == "sample")
    assert sample_mod["action_titles"]["do_thing"] == "Do Thing"


def test_generate_settings_dialog_tabs_missing_template(tmp_path):
    with pytest.raises(FileNotFoundError, match="Template not found"):
        generate_settings_dialog_tabs([], str(tmp_path / "missing.tpl"), str(tmp_path / "out.xdl"))


def test_patch_description_xml_missing_template(tmp_path):
    with pytest.raises(FileNotFoundError, match="description.xml.tpl not found"):
        patch_description_xml(str(tmp_path))


def test_generate_settings_dialog_tabs_missing_marker(tmp_path):
    tpl = tmp_path / "bad.tpl"
    # Missing END AUTO_GENERATED_TABS
    tpl.write_text(
        '<dlg:window xmlns:dlg="http://openoffice.org/2000/dialog">\n'
        '<dlg:bulletinboard>\n'
        '<!-- AUTO_GENERATED_TABS -->\n'
        '<!-- AUTO_GENERATED_PAGES -->\n'
        '<!-- END AUTO_GENERATED_PAGES -->\n'
        '</dlg:bulletinboard>\n'
        '</dlg:window>\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Required marker '<!-- END AUTO_GENERATED_TABS -->' missing"):
        generate_settings_dialog_tabs([], str(tpl), str(tmp_path / "out.xdl"))


def test_write_if_changed_atomic(tmp_path, monkeypatch):
    import os

    target = tmp_path / "target.txt"
    target.write_text("initial", encoding="utf-8")

    def failing_replace(src, dst):
        raise OSError("Simulated disk error during atomic replace")

    monkeypatch.setattr(os, "replace", failing_replace)

    with pytest.raises(OSError, match="Simulated disk error"):
        write_if_changed(str(target), "new content")

    # Original content preserved intact
    assert target.read_text(encoding="utf-8") == "initial"
    # No temporary files left behind in the directory
    remaining_files = [p.name for p in tmp_path.iterdir()]
    assert remaining_files == ["target.txt"]


def test_generate_settings_dialog_tabs_idempotent(tmp_path):
    modules = find_modules(str(_PLUGIN_DIR))
    tpl_path = _REPO_ROOT / "extension" / "Dialogs" / "SettingsDialog.xdl.tpl"
    out1 = tmp_path / "SettingsDialog.xdl"
    out2 = tmp_path / "SettingsDialog_round2.xdl"

    generate_settings_dialog_tabs(modules, str(tpl_path), str(out1))
    content1 = out1.read_text(encoding="utf-8")

    # Second run with same input produces byte-identical output
    generate_settings_dialog_tabs(modules, str(tpl_path), str(out1))
    content2 = out1.read_text(encoding="utf-8")
    assert content1 == content2

    # Running on already-spliced output also preserves exact output
    generate_settings_dialog_tabs(modules, str(out1), str(out2))
    content3 = out2.read_text(encoding="utf-8")
    assert content1 == content3


def test_collect_menu_titles_action_overrides_menu_titles_and_manifest_does_not_mutate(tmp_path):
    modules = [
        {
            "name": "core",
            "menu_titles": {
                "main.settings": "Settings",
                "vision.open_settings": "Fallback OCR",
            },
        },
        {
            "name": "vision",
            "actions": {
                "open_settings": {"title": "OCR settings..."},
            },
        },
    ]
    generate_manifest_py(modules, str(tmp_path / "_manifest.py"))
    # generate_manifest_py must not strip menu_titles from caller dicts.
    assert "menu_titles" in modules[0]
    titles = collect_menu_titles(modules)
    assert titles == {
        "main.settings": "Settings",
        "vision.open_settings": "OCR settings...",
    }


def test_patch_addons_xcu_titles_updates_menubar_toolbar_nested_and_preserves_format(tmp_path):
    sample = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<oor:component-data xmlns:oor="http://openoffice.org/2001/registry" xmlns:xs="http://www.w3.org/2001/XMLSchema" oor:name="Addons" oor:package="org.openoffice.Office">\n'
        '  <node oor:name="AddonUI">\n'
        '    <node oor:name="OfficeMenuBar">\n'
        '      <node oor:name="org.extension.writeragent.menubar" oor:op="replace">\n'
        '        <prop oor:name="Title" oor:type="xs:string">\n'
        '          <value xml:lang="en-US">WriterAgent</value>\n'
        '        </prop>\n'
        '        <!-- Node names M01… control order. -->\n'
        '        <node oor:name="Submenu">\n'
        '          <node oor:name="M01" oor:op="replace">\n'
        '            <prop oor:name="Title">\n'
        '              <value xml:lang="en-US">Old OCR</value>\n'
        '            </prop>\n'
        '            <prop oor:name="URL">\n'
        '              <value>org.extension.writeragent:vision.open_settings</value>\n'
        '            </prop>\n'
        '          </node>\n'
        '          <node oor:name="M02" oor:op="replace">\n'
        '            <prop oor:name="Title">\n'
        '              <value xml:lang="en-US">Untouched Custom</value>\n'
        '            </prop>\n'
        '            <prop oor:name="URL">\n'
        '              <value>org.extension.writeragent:custom.unknown</value>\n'
        '            </prop>\n'
        '          </node>\n'
        '          <node oor:name="M17" oor:op="replace">\n'
        '            <prop oor:name="Title">\n'
        '              <value xml:lang="en-US">Old Debug</value>\n'
        '            </prop>\n'
        '            <prop oor:name="URL">\n'
        '              <value>org.extension.writeragent:main.NoOp</value>\n'
        '            </prop>\n'
        '            <node oor:name="Submenu">\n'
        '              <node oor:name="M17a" oor:op="replace">\n'
        '                <prop oor:name="Title">\n'
        '                  <value xml:lang="en-US">Old Format Tests</value>\n'
        '                </prop>\n'
        '                <prop oor:name="URL">\n'
        '                  <value>org.extension.writeragent:main.RunFormatTests</value>\n'
        '                </prop>\n'
        '              </node>\n'
        '            </node>\n'
        '          </node>\n'
        '        </node>\n'
        '      </node>\n'
        '    </node>\n'
        '    <node oor:name="OfficeToolBar">\n'
        '      <node oor:name="org.extension.writeragent.toolbar" oor:op="replace">\n'
        '        <node oor:name="t1" oor:op="replace">\n'
        '          <prop oor:name="URL">\n'
        '            <value>org.extension.writeragent:writer.review_prev</value>\n'
        '          </prop>\n'
        '          <prop oor:name="Title">\n'
        '            <value xml:lang="en-US">Old Prev</value>\n'
        '          </prop>\n'
        '          <prop oor:name="ImageIdentifier" oor:type="xs:string">\n'
        '            <value />\n'
        '          </prop>\n'
        '        </node>\n'
        '      </node>\n'
        '    </node>\n'
        '  </node>\n'
        '</oor:component-data>\n'
    )
    xcu = tmp_path / "Addons.xcu"
    xcu.write_text(sample, encoding="utf-8")

    titles = {
        "vision.open_settings": "OCR & Vision...",
        "main.NoOp": "Debug",
        "main.RunFormatTests": "Run format tests",
        "writer.review_prev": "◀ Prev",
    }
    changed = patch_addons_xcu_titles(str(xcu), titles, "org.extension.writeragent:")
    assert changed == 4

    patched = xcu.read_text(encoding="utf-8")
    assert "<!-- Node names M01… control order. -->" in patched
    assert "<value />" in patched
    assert '<value xml:lang="en-US">WriterAgent</value>' in patched
    assert '<value xml:lang="en-US">Untouched Custom</value>' in patched
    assert '<value xml:lang="en-US">OCR &amp; Vision...</value>' in patched
    assert '<value xml:lang="en-US">Debug</value>' in patched
    assert '<value xml:lang="en-US">Run format tests</value>' in patched
    assert '<value xml:lang="en-US">◀ Prev</value>' in patched

    # Second run is a byte-identical no-op.
    assert patch_addons_xcu_titles(str(xcu), titles, "org.extension.writeragent:") == 0
    assert xcu.read_text(encoding="utf-8") == patched
