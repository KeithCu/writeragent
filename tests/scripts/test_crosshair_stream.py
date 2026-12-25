# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for scripts/crosshair_stream.py target discovery."""

from __future__ import annotations

import importlib
import typing
from operator import attrgetter
from pathlib import Path

from scripts.crosshair_stream import classify_line, cover_fqns_for_module, discover_deal_plugin_files, plugin_path_to_module_fqn

_PLUGIN_ROOT = Path(__file__).resolve().parents[2] / "plugin"


def test_discover_skips_modules_that_mention_deal_only_in_comments(tmp_path: Path) -> None:
    root = tmp_path / "plugin"
    root.mkdir()
    (root / "mentions.py").write_text(
        '"""Docstring names @deal.pre."""\n\n\ndef f() -> int:\n    # fights the @deal.ensure rule\n    return 1\n',
        encoding="utf-8",
    )
    (root / "decorated.py").write_text(
        "from plugin.framework.deal_shim import deal\n\n\n"
        "@deal.post(lambda result: result == 1)\ndef f() -> int:\n    return 1\n",
        encoding="utf-8",
    )
    assert discover_deal_plugin_files(root) == [root / "decorated.py"]


def test_require_deal_keeps_only_deal_rooted_decorators(tmp_path: Path) -> None:
    root = tmp_path / "plugin"
    root.mkdir()
    path = root / "mod.py"
    path.write_text(
        "import functools\nfrom plugin.framework.deal_shim import deal\n\n\n"
        "def _deal_ok(x):\n    return True\n\n\n"
        "@functools.wraps(_deal_ok)\ndef wrapped(x):\n    return x\n\n\n"
        "@deal.pre(_deal_ok)\ndef checked(x):\n    return x\n\n\n"
        "def off(x):\n    # crosshair: off\n    return x\n",
        encoding="utf-8",
    )
    assert cover_fqns_for_module(path, require_deal=True) == ["plugin.mod.checked"]
    assert cover_fqns_for_module(path) == ["plugin.mod.wrapped", "plugin.mod.checked"]


def test_target_without_checkable_contracts_is_logged_as_skip() -> None:
    classified = classify_line("WARNING: Targets found, but contain no checkable functions.", "check")
    assert classified is not None and classified.tag == "CHECK SKIP"


def test_swept_functions_have_resolvable_type_hints() -> None:
    """CrossHair drops the contracts of a function whose hints ``get_type_hints`` cannot resolve."""
    unresolved = []
    for path in discover_deal_plugin_files(_PLUGIN_ROOT):
        module_fqn = plugin_path_to_module_fqn(path)
        for fqn in cover_fqns_for_module(path, require_deal=True):
            func = attrgetter(fqn.removeprefix(f"{module_fqn}."))(importlib.import_module(module_fqn))
            try:
                typing.get_type_hints(func)
            except NameError as exc:
                unresolved.append(f"{fqn}: {exc}")
    assert not unresolved
