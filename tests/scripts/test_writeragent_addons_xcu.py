# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Structural tests for WriterAgent extension/Addons.xcu menu order and Context."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

_OOR_NS = "http://openoffice.org/2001/registry"
_OOR_NAME = "{%s}name" % _OOR_NS

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ADDONS_XCU = _REPO_ROOT / "extension" / "Addons.xcu"

_FULL_CONTEXT = (
    "com.sun.star.sheet.SpreadsheetDocument,"
    "com.sun.star.text.GlobalDocument,"
    "com.sun.star.text.TextDocument,"
    "com.sun.star.text.WebDocument,"
    "com.sun.star.drawing.DrawingDocument,"
    "com.sun.star.presentation.PresentationDocument"
)

_CALC_SVC = "com.sun.star.sheet.SpreadsheetDocument"
_WRITER_SVC = "com.sun.star.text.TextDocument"

_PROTOCOL = "org.extension.writeragent:"


def _prop_text(node: ET.Element, prop_name: str) -> str | None:
    for prop in node.findall("prop"):
        if prop.get(_OOR_NAME) == prop_name:
            value = prop.find("value")
            if value is not None and value.text:
                return value.text.strip()
    return None


def _find_menubar(root: ET.Element) -> ET.Element:
    for node in root.iter("node"):
        if node.get(_OOR_NAME) == "org.extension.writeragent.menubar":
            return node
    raise AssertionError("org.extension.writeragent.menubar not found")


def _submenu_node(menubar: ET.Element) -> ET.Element:
    return next(n for n in menubar.findall("node") if n.get(_OOR_NAME) == "Submenu")


def _submenu_items(menubar: ET.Element) -> dict[str, ET.Element]:
    by_url: dict[str, ET.Element] = {}
    for item in _submenu_node(menubar).findall("node"):
        url = _prop_text(item, "URL")
        if url:
            by_url[url] = item
    return by_url


def _ordered_names(menubar: ET.Element) -> list[str]:
    return [item.get(_OOR_NAME) or "" for item in _submenu_node(menubar).findall("node")]


def _debug_submenu(menubar: ET.Element) -> ET.Element:
    debug = _submenu_items(menubar)[_PROTOCOL + "main.NoOp"]
    return next(n for n in debug.findall("node") if n.get(_OOR_NAME) == "Submenu")


def test_writeragent_menubar_has_full_context():
    root = ET.parse(_ADDONS_XCU).getroot()
    assert _prop_text(_find_menubar(root), "Context") == _FULL_CONTEXT


def test_writeragent_shared_items_have_explicit_full_context():
    root = ET.parse(_ADDONS_XCU).getroot()
    items = _submenu_items(_find_menubar(root))
    shared_urls = (
        _PROTOCOL + "chatbot.extend_selection",
        _PROTOCOL + "chatbot.edit_selection",
        _PROTOCOL + "scripting.run_python_dialog",
        _PROTOCOL + "embeddings.search_dialog",
        _PROTOCOL + "mcp.toggle_server",
        _PROTOCOL + "mcp.server_status",
        _PROTOCOL + "main.settings",
        _PROTOCOL + "vision.open_settings",
        _PROTOCOL + "scripting.reset_python_session",
        _PROTOCOL + "main.report_bug",
    )
    for url in shared_urls:
        assert url in items, f"missing menu item {url}"
        assert _prop_text(items[url], "Context") == _FULL_CONTEXT, url


def test_writeragent_calc_only_items():
    root = ET.parse(_ADDONS_XCU).getroot()
    items = _submenu_items(_find_menubar(root))
    for url in (
        _PROTOCOL + "scripting.edit_python_cell",
        _PROTOCOL + "calc.convert_spreadsheet_to_python",
        _PROTOCOL + "calc.convert_vba_functions",
    ):
        assert url in items, f"missing menu item {url}"
        ctx = _prop_text(items[url], "Context")
        assert ctx == _CALC_SVC, url
        assert _WRITER_SVC not in (ctx or "")


def test_writeragent_writer_only_top_level_items():
    root = ET.parse(_ADDONS_XCU).getroot()
    items = _submenu_items(_find_menubar(root))
    for url in (
        _PROTOCOL + "textanalytics.open_dialog",
        _PROTOCOL + "writer.insert_latex_dialog",
    ):
        assert url in items, f"missing menu item {url}"
        ctx = _prop_text(items[url], "Context")
        assert ctx == _WRITER_SVC, url
        assert _CALC_SVC not in (ctx or "")
    assert _prop_text(items[_PROTOCOL + "writer.insert_latex_dialog"], "Title") == "Insert LaTeX Math..."


def test_writeragent_jupyter_is_not_a_menu_item():
    """File → Open is the Jupyter path; no menubar or Debug item."""
    root = ET.parse(_ADDONS_XCU).getroot()
    menubar = _find_menubar(root)
    jupyter = _PROTOCOL + "scripting.import_ipynb"
    items = _submenu_items(menubar)
    assert jupyter not in items
    debug_urls = [
        _prop_text(item, "URL") for item in _debug_submenu(menubar).findall("node")
    ]
    assert jupyter not in debug_urls


def test_writeragent_notebook_run_is_not_a_menu_item():
    """Run All / From Here / Stop are hamburger-only when a notebook registry exists."""
    root = ET.parse(_ADDONS_XCU).getroot()
    items = _submenu_items(_find_menubar(root))
    debug_urls = [
        _prop_text(item, "URL") for item in _debug_submenu(_find_menubar(root)).findall("node")
    ]
    for url in (
        _PROTOCOL + "notebook.run_all",
        _PROTOCOL + "notebook.run_from_here",
        _PROTOCOL + "notebook.stop",
    ):
        assert url not in items
        assert url not in debug_urls


def test_writeragent_node_names_are_sort_stable():
    root = ET.parse(_ADDONS_XCU).getroot()
    names = _ordered_names(_find_menubar(root))
    assert names == sorted(names)
    debug_names = [
        item.get(_OOR_NAME) or ""
        for item in _debug_submenu(_find_menubar(root)).findall("node")
    ]
    assert debug_names == sorted(debug_names)


def _has_image_identifier(node: ET.Element) -> bool:
    return any(prop.get(_OOR_NAME) == "ImageIdentifier" for prop in node.findall("prop"))


def test_writeragent_mcp_items_reserve_icon_slot():
    root = ET.parse(_ADDONS_XCU).getroot()
    items = _submenu_items(_find_menubar(root))
    assert _has_image_identifier(items[_PROTOCOL + "mcp.server_status"])
    assert not _has_image_identifier(items[_PROTOCOL + "mcp.toggle_server"])


def test_writeragent_toolbar_has_no_notebook_run_actions():
    root = ET.parse(_ADDONS_XCU).getroot()
    toolbar = None
    for node in root.iter("node"):
        if node.get(_OOR_NAME) == "org.extension.writeragent.toolbar":
            toolbar = node
            break
    assert toolbar is not None
    urls = []
    for item in toolbar.findall("node"):
        url = _prop_text(item, "URL")
        if url:
            urls.append(url)
    assert _PROTOCOL + "notebook.run_all" not in urls
    assert _PROTOCOL + "notebook.run_from_here" not in urls
    assert _PROTOCOL + "notebook.stop" not in urls


def test_static_menu_titles_cover_addons_commands():
    import sys

    scripts_dir = str(_REPO_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)

    from generate_manifest import load_sorted_modules
    from manifest_registry import collect_menu_titles
    from plugin._manifest import MENU_TITLES, MODULES

    yaml_titles = collect_menu_titles(load_sorted_modules())
    manifest_titles: dict[str, str] = dict(MENU_TITLES)
    for mod in MODULES:
        mod_name = mod.get("name", "")
        for act, title in mod.get("action_titles", {}).items():
            manifest_titles[f"{mod_name}.{act}"] = title

    root = ET.parse(_ADDONS_XCU).getroot()
    assert _prop_text(_find_menubar(root), "Title") == "WriterAgent"

    prefix = "org.extension.writeragent:"
    seen_cmds: set[str] = set()
    for root_node in root.iter("node"):
        node_name = root_node.get(_OOR_NAME)
        if node_name in ("org.extension.writeragent.menubar", "org.extension.writeragent.toolbar"):
            for item in root_node.iter("node"):
                url = _prop_text(item, "URL")
                if not url or url == "private:separator" or not url.startswith(prefix):
                    continue
                cmd = url[len(prefix) :]
                seen_cmds.add(cmd)
                assert cmd in yaml_titles, f"Missing module.yaml menu title for {cmd}"
                assert cmd in manifest_titles, f"Missing static menu title in _manifest.py for {cmd}"
                xcu_title = _prop_text(item, "Title")
                assert xcu_title == yaml_titles[cmd], f"{cmd}: Addons.xcu Title {xcu_title!r} != yaml {yaml_titles[cmd]!r}"
                assert xcu_title == manifest_titles[cmd], f"{cmd}: Addons.xcu Title {xcu_title!r} != manifest {manifest_titles[cmd]!r}"
    assert seen_cmds
