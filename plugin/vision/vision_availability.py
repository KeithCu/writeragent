# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Gate specialized domains (vision/OCR and mcp) on Settings configuration (fast, no package/network probe)."""

from __future__ import annotations

import logging
from typing import Any, Callable

from plugin.framework.constants import DELEGATE_SUBAGENT_TOOL
from plugin.scripting.sandbox import configured_venv_python

log = logging.getLogger(__name__)

_VISION_TOOL_NAME = "image_extract_structure"


def specialized_domain_available(domain: str) -> bool:
    """Whether a specialized domain can actually run, for the exposure layers that advertise it.

    Both the discovery catalog and the MCP tool list consult this single rule so
    a capability is advertised consistently across exposure modes.

    Unknown domains are available: the default is to advertise, and only a domain with a known
    prerequisite opts into being gated (``vision`` requires a Settings venv; ``mcp`` requires at
    least one configured external MCP server).
    """
    if domain == "vision":
        return vision_venv_configured()
    if domain == "mcp":
        # Lazy: LibrePy ships plugin/vision/ without plugin/mcp_client/ or plugin/mcp_server/.
        try:
            from plugin.mcp_client.client import configured_servers
        except ImportError:
            return False

        return bool(configured_servers())
    return True


def vision_venv_configured() -> bool:
    """True when Settings venv path is set and a python executable resolves (no import probe).

    Used for schema/prompt gating on the main-thread Send path. Missing Docling/Paddle
    packages surface at OCR runtime or via Settings → Python → Test.
    """
    return configured_venv_python() is not None


def filter_vision_specialized_tools(tools: list[Any]) -> list[Any]:
    """Omit image_extract_structure when no Settings venv is configured."""
    if vision_venv_configured():
        return tools
    return [t for t in tools if t.name != _VISION_TOOL_NAME]


def filter_delegate_domains(schemas: list[dict[str, Any]], keep: Callable[[str], bool]) -> list[dict[str, Any]]:
    """Filter ``domain.enum`` on ``delegate_to_subagent`` schemas (OpenAI or MCP shape) using *keep*."""
    out: list[dict[str, Any]] = []
    for schema in schemas:
        fn = schema.get("function") if isinstance(schema, dict) else None
        holder = fn if isinstance(fn, dict) else (schema if isinstance(schema, dict) else None)
        if not isinstance(holder, dict) or holder.get("name") != DELEGATE_SUBAGENT_TOOL:
            out.append(schema)
            continue
        params_key = "parameters" if isinstance(fn, dict) else "inputSchema"
        params = holder.get(params_key)
        props = params.get("properties") if isinstance(params, dict) else None
        domain_prop = props.get("domain") if isinstance(props, dict) else None
        enum = domain_prop.get("enum") if isinstance(domain_prop, dict) else None
        if not isinstance(params, dict) or not isinstance(props, dict) or not isinstance(domain_prop, dict) or not isinstance(enum, list):
            out.append(schema)
            continue
        kept = [d for d in enum if keep(str(d))]
        if len(kept) == len(enum):
            out.append(schema)
            continue
        # Copy only the path being changed; deepcopy of the whole schema would run on
        # every get_schemas call while a domain is unconfigured.
        new_domain = {**domain_prop, "enum": kept}
        new_params = {**params, "properties": {**props, "domain": new_domain}}
        if isinstance(fn, dict):
            out.append({**schema, "function": {**fn, params_key: new_params}})
        else:
            out.append({**schema, params_key: new_params})
    return out


def filter_unavailable_delegate_domains(schemas: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Remove unavailable domains (such as ``vision`` or ``mcp``) from delegate gateway domain enums."""
    return filter_delegate_domains(schemas, specialized_domain_available)


def drop_unavailable_domains(schemas: Any, registry: Any, ctx: Any) -> Any:
    """Remove tools whose specialized domain cannot run on this install.

    Keeps the flat tool list consistent with the discovery catalog, which hides
    the same domains. Only domains with a known prerequisite are affected.
    """
    # No ctx means a static listing, which keeps every domain so a server added later in Settings still validates.
    if ctx is None:
        return schemas

    kept = []
    for schema in schemas:
        name = schema.get("name") if isinstance(schema, dict) else None
        domain = None
        if name:
            tool = registry.get(name)
            domain = getattr(tool, "specialized_domain", None) if tool is not None else None
        if domain and not specialized_domain_available(str(domain)):
            continue
        kept.append(schema)
    return kept
