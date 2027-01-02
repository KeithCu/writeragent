# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""transform_document_structure tool — Collabora-compatible slide transform DSL."""

from typing import Any

from plugin.draw.base import DRAW_AND_IMPRESS

from plugin.draw.transform_engine import SlideCommandEngine
from plugin.draw.transform_schema import COLLABORA_TRANSFORM_DSL_URL, TRANSFORM_PARAM_DESCRIPTION, parse_transform_argument
from plugin.framework.tool import ToolBase, ToolBaseDummy, ToolContext


class TransformDocumentStructure(ToolBase, ToolBaseDummy):  # type: ignore[misc]  # pyright: ignore[reportIncompatibleVariableOverride]
    """Apply a JSON command sequence to transform Draw/Impress document structure.

    Disabled for default LLM tool lists (ToolBaseDummy). To re-enable, three
    decisions must be made together: drop ToolBaseDummy, set tier to "specialized",
    and shorten the registered description so the full DSL stays in documentation.
    Exposing the tool also requires an allowlist of allowed .uno command names, as
    arbitrary UNO dispatch is unsafe (matching Collabora's GetKitUnoCommandList gate).
    Manual calls: ``TransformDocumentStructure().execute(ctx, transform=...)``.
    Its unit and UNO tests were removed because the tool is dormant (restore from
    git history before f248e19cb when re-enabling).
    """

    name: str | None = "transform_document_structure"
    tier: str = "core"
    is_mutation: bool | None = True
    uno_services: list[str] | None = DRAW_AND_IMPRESS
    description: str = ("Transform the currently-open document's structure using a JSON command sequence. Supports Impress slide operations (navigation, layouts, text, formatting) and document-level UNO commands. Canonical DSL: %s\n\n%s") % (COLLABORA_TRANSFORM_DSL_URL, TRANSFORM_PARAM_DESCRIPTION)
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {"transform": {"type": "string", "description": "JSON transformation commands (Collabora SlideCommands schema)."}, "summary": {"type": "string", "description": "Optional markdown summary of changes (reserved for future approval UI; ignored in V1)."}},
        "required": ["transform"],
    }

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        raw = kwargs.get("transform")
        transform_obj, err = parse_transform_argument(raw)
        if err:
            return self._tool_error(err)
        assert transform_obj is not None
        engine = SlideCommandEngine(ctx)
        result = engine.apply(transform_obj)
        if result.get("status") == "error":
            return self._tool_error(
                result.get("message", "Transform failed"),
                code=str(result.get("code") or "TOOL_EXECUTION_ERROR"),
                applied=result.get("applied"),
                warnings=result.get("warnings"),
                failed_at=result.get("failed_at"),
                current_slide=result.get("current_slide"),
            )
        return result
