# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""WriterAgent's import rule for sandboxed scripts: public plugin modules, writeragent.X aliases, python_extra_modules parsing, and the AliasImporter authorizer."""

from __future__ import annotations

from typing import TYPE_CHECKING

from plugin.framework.uno_bootstrap import set_alias_authorizer
from plugin.scripting.sandbox_policy import active_blocked_imports, active_extra_imports, matches_prefix

if TYPE_CHECKING:
    from collections.abc import Sequence

# DANGEROUS_MODULES blocks `plugin`, so these are the only `plugin.*` modules a script
# can import. Each entry also opens its `writeragent.X` spelling, and every other
# `writeragent.X` alias is refused, so scripts cannot reach host modules such as
# `plugin.framework.config`. `import writeragent` maps to `plugin.scripting.writeragent_api`.
# Matching is exact, so a `.*` entry is silently ignored; list each submodule. Never add
# wildcard matching here: a blanket `writeragent.*` would open every plugin module,
# including `plugin.framework.config`. The two `writeragent.*` entries are aliases whose
# plugin module stays blocked.
PUBLIC_PLUGIN_IMPORTS: frozenset[str] = frozenset((
    "plugin.scripting.writeragent_api",
    "plugin.scripting.host_tool_call",
    "plugin.scripting.writeragent_namespace",
    "plugin.scripting.payload_codec",
    "plugin.scripting.analysis",
    "plugin.scripting.viz",
    "plugin.scripting.symbolic",
    "plugin.scripting.units",
    "plugin.scripting.text_analytics",  # trusted text analytics (spaCy) for Run Python Script + direct imports in user scripts
    "plugin.scripting.quant",
    "plugin.scripting.optimize",
    "plugin.scripting.forecast",
    "plugin.scripting.calc_functions",
    "plugin.scripting.vba",  # what functions translated from VBA import
    "plugin.framework.color",  # pure stdlib, no UNO, no host state, so safe to expose as wa.color
    "writeragent.vision",  # ``from writeragent.vision import run_vision`` (not plugin.vision.venv.vision)
    "writeragent.scripting.duckdb_sql",  # SQL templates; ``plugin.scripting.duckdb_sql`` itself stays refused
))


def _alias_real_module(name: str) -> str | None:
    """Plugin module a ``writeragent`` alias import loads, else ``None``."""
    if name == "writeragent":
        return "plugin.scripting.writeragent_api"
    if name.startswith("writeragent."):
        return "plugin" + name[len("writeragent"):]
    return None


def import_authorized(
    name: str,
    authorized_imports: Sequence[str] | None = None,
    blocked_imports: Sequence[str] | None = None,
) -> bool:
    """Whether *name* is allowed by the sandbox import policy.

    Default-allow with a short explicit blocklist. Order:
    1. explicit extras (authorized_imports or SANDBOX_EXTRA_MODULES) win;
    2. public plugin modules (PUBLIC_PLUGIN_IMPORTS) pass the plugin block and the alias gate;
    3. non-public writeragent.* alias is rejected;
    4. otherwise rejected if name matches active blocklist.
    """
    # crosshair: off
    if not name:
        return False
    extras = tuple(authorized_imports) if authorized_imports else tuple(active_extra_imports())
    real = _alias_real_module(name)
    for n in (name, real):
        if n and matches_prefix(n, extras):
            return True
    for n in (name, real):
        if n and n in PUBLIC_PLUGIN_IMPORTS:
            return True
    if real is not None:
        return False
    blocked = tuple(blocked_imports) if blocked_imports is not None else tuple(active_blocked_imports())
    return not matches_prefix(name, blocked)


def alias_has_authorized_child(fullname: str) -> bool:
    """Parent package walk for AliasImporter: returns True if fullname has an authorized child."""
    if not fullname:
        return False
    prefix = fullname + "."
    if fullname == "writeragent" or fullname.startswith("writeragent."):
        other = "plugin" + fullname[len("writeragent"):]
    elif fullname == "plugin" or fullname.startswith("plugin."):
        other = "writeragent" + fullname[len("plugin"):]
    else:
        other = ""
    other_prefix = (other + ".") if other else ""
    for entry in (*PUBLIC_PLUGIN_IMPORTS, *active_extra_imports()):
        if entry.endswith(".*"):
            entry = entry[:-2]
        if entry.startswith(prefix) or (other_prefix and entry.startswith(other_prefix)):
            return True
    return False


def parse_extra_modules(text: str) -> tuple[str, ...]:
    if not text or not text.strip():
        return ()
    cleaned: list[str] = []
    for item in (part.strip() for part in text.split(",")):
        if not item:
            continue
        if len(item) > 62:
            raise ValueError(f"Module name too long (max 62 characters): {item!r}")
        parts = item.split(".")
        if not all(p.isidentifier() for p in parts):
            raise ValueError(f"Invalid module identifier: {item!r}")
        cleaned.append(item)
    return tuple(dict.fromkeys(cleaned))


def install_alias_authorizer() -> None:
    """Register sandbox import checks for ``writeragent`` AliasImporter (explicit entry points only)."""
    set_alias_authorizer(import_authorized, alias_has_authorized_child)
