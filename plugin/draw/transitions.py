# Copyright (c) David Berlioz
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Impress slide transition and layout tools."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
import uno

from plugin.doc.compound_undo import edit_with_property_undo
from plugin.draw.base import DRAW_PAGE_PROPERTY, ToolDrawSlideLayoutBase, ToolDrawSlideTransitionsBase
from plugin.draw.bridge import SLIDE_TYPING_NO_UNDO_WARNING, SLIDE_TYPING_WARNING, DrawBridge
from plugin.draw.layouts import (
    apply_slide_layout,
    available_layout_names,
    layout_id,
    layout_name,
    unknown_layout_error,
)
from plugin.framework.errors import append_warnings, available_miss_details, is_disposal, uno_read
from plugin.framework.i18n import _

if TYPE_CHECKING:
    from plugin.framework.tool import ToolContext


# Named FadeEffect values for agent convenience. The UNO member is key.upper().
_FADE_EFFECTS = frozenset({
    "none",
    "fade_from_left", "fade_from_top", "fade_from_right", "fade_from_bottom",
    "fade_to_center", "fade_from_center",
    "move_from_left", "move_from_top", "move_from_right", "move_from_bottom",
    "roll_from_left", "roll_from_top", "roll_from_right", "roll_from_bottom",
    "uncover_to_left", "uncover_to_top", "uncover_to_right", "uncover_to_bottom",
    "open_vertical", "open_horizontal", "close_vertical", "close_horizontal",
    "dissolve", "random",
})

_ADVANCE_MODES: dict[int, str] = {0: "on_click", 1: "auto", 2: "semi_auto"}
_ADVANCE_CHANGES: dict[str, int] = {name: change for change, name in _ADVANCE_MODES.items()}
_SPEED_ENUM: tuple[str, ...] = ("slow", "medium", "fast")

# Underlying transition properties snapshotted for undo. Effect is a view of Transition*
# (sd/source/core/EffectMigration.cxx:SetFadeEffect), Speed is a rounded view of
# TransitionDuration (sd/source/ui/unoidl/unopage.cxx), and Duration rounds HighResDuration.
TRANSITION_UNDO_PROPS: tuple[str, ...] = (
    "TransitionType",
    "TransitionSubtype",
    "TransitionDirection",
    "TransitionFadeColor",
    "TransitionDuration",
    "HighResDuration",
    "Change",
)


def _pres_enum(type_name: str, member: str) -> Any:
    """One com.sun.star.presentation enum member."""
    # uno.Enum builds the member by name, so no com.sun.star.presentation import is needed.
    return uno.Enum("com.sun.star.presentation.%s" % type_name, member)


def _transition_enum_name(value: Any) -> str:
    """Lowercase a UNO enum `.value`, or `str(value)` when the object has no `.value`."""
    return value.value.lower() if hasattr(value, "value") else str(value).lower()


class GetSlideTransition(ToolDrawSlideTransitionsBase):
    """Read the current transition settings from a slide."""

    name: str | None = "slide_get_transition"
    description: str = "Get the transition effect, speed, duration, and advance mode for an Impress slide."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {"page": DRAW_PAGE_PROPERTY}, "required": []}

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        page, page_idx = DrawBridge(ctx.doc).resolve_page(kwargs.get("page"), active_page_index=ctx.active_page_index)

        # Missing Effect/Speed/Duration/TransitionDuration/Change properties get per-field
        # defaults via uno_read ("none", "medium", 0, None, on_click). Disposal still propagates.
        effect = uno_read(lambda: _transition_enum_name(page.getPropertyValue("Effect")), "none")
        speed = uno_read(lambda: _transition_enum_name(page.getPropertyValue("Speed")), "medium")
        duration = uno_read(lambda: page.getPropertyValue("Duration"), 0)
        transition_duration = uno_read(lambda: page.getPropertyValue("TransitionDuration"), None)
        change = uno_read(lambda: page.getPropertyValue("Change"), 0)

        return {
            "status": "ok",
            "page": page_idx,
            "effect": effect,
            "speed": speed,
            "duration": duration,
            "transition_duration": transition_duration,
            "advance": _ADVANCE_MODES.get(change, "on_click"),
        }


class SetSlideTransition(ToolDrawSlideTransitionsBase):
    """Set the transition effect on a slide."""

    name: str | None = "slide_set_transition"
    description: str = (
        "Set the transition effect on an Impress slide. "
        "Effects: none, fade_from_left/top/right/bottom, "
        "move_from_left/top/right/bottom, dissolve, random, "
        "open_vertical/horizontal, close_vertical/horizontal, "
        "roll_from_left/top/right/bottom, "
        "uncover_to_left/top/right/bottom, fade_to_center, fade_from_center. "
        "Speed: slow, medium, fast. "
        "Advance: on_click, auto, semi_auto (set duration for auto-advance)."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "page": DRAW_PAGE_PROPERTY,
            "effect": {"type": "string", "description": ("Transition effect name (e.g. 'dissolve', 'fade_from_left', 'random', 'none'). Case-insensitive.")},
            "speed": {"type": "string", "enum": list(_SPEED_ENUM), "description": "Transition speed (default: medium)."},
            "duration": {"type": "integer", "description": "Auto-advance duration in seconds (0 = manual advance)."},
            "transition_duration": {"type": "number", "description": "Transition animation time in seconds (e.g. 1.5)."},
            "advance": {"type": "string", "enum": list(_ADVANCE_CHANGES), "description": "How to advance: on_click (default), auto, or semi_auto (object effects run automatically, click still changes the page)."},
        },
        "required": [],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        page, page_idx = DrawBridge(ctx.doc).resolve_page(kwargs.get("page"), active_page_index=ctx.active_page_index)
        # Values are plain data until the write loop. _pres_enum stays inside
        # the try so ImportError is still "Could not update slide transition".
        ops: list[tuple[str, str, Any]] = []

        effect = kwargs.get("effect")
        if effect is not None:
            effect_key = str(effect).strip().lower()
            if effect_key not in _FADE_EFFECTS:
                avail = sorted(_FADE_EFFECTS)
                return self._tool_error(
                    "Unknown effect: %s" % effect,
                    available=avail,
                    **available_miss_details(str(effect), avail),
                )
            ops.append(("effect", "Effect", effect_key.upper()))

        # Speed and TransitionDuration are one double in LibreOffice (sd/source/ui/unoidl/unopage.cxx, WID_PAGE_SPEED writes setTransitionDuration: slow 3 s, medium 2 s, fast 1 s), so transition_duration wins when both are passed.
        td = kwargs.get("transition_duration")
        speed = kwargs.get("speed")
        if td is not None:
            ops.append(("transition_duration", "TransitionDuration", float(td)))
        elif speed is not None:
            ops.append(("speed", "Speed", str(speed).upper()))

        duration = kwargs.get("duration")
        if duration is not None:
            ops.append(("duration", "Duration", int(duration)))

        advance = kwargs.get("advance")
        if advance is not None:
            ops.append(("advance", "Change", _ADVANCE_CHANGES[advance]))

        updated: list[str] = []

        def write() -> None:
            for label, prop, val in ops:
                if prop == "Effect":
                    val = _pres_enum("FadeEffect", val)
                elif prop == "Speed":
                    val = _pres_enum("AnimationSpeed", val)
                page.setPropertyValue(prop, val)
                updated.append(label)

        try:
            edit_with_property_undo(ctx.doc, _("Slide transition"), [(page, TRANSITION_UNDO_PROPS)], write)
        except Exception as exc:
            if is_disposal(exc):
                raise
            return self._tool_error("Could not update slide transition: %s" % exc)

        return {"status": "ok", "page": page_idx, "updated": updated}


class GetSlideLayout(ToolDrawSlideLayoutBase):
    """Get the layout of an Impress slide."""

    name: str | None = "slide_get_layout"
    description: str = "Get the layout type of an Impress slide. Returns the layout ID and a human-readable name."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {"page": DRAW_PAGE_PROPERTY}, "required": []}

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        page, page_idx = DrawBridge(ctx.doc).resolve_page(kwargs.get("page"), active_page_index=ctx.active_page_index)
        current_id = page.Layout
        layout_name_str = layout_name(current_id)
        return {"status": "ok", "page": page_idx, "layout_id": current_id, "layout_name": layout_name_str, "available_layouts": available_layout_names()}


class SetSlideLayout(ToolDrawSlideLayoutBase):
    """Set the layout of an Impress slide."""

    name: str | None = "slide_set_layout"
    description: str = (
        "Set the layout of an Impress slide. Layouts: blank, title, text, title_only, two_column_text, text_and_chart, chart, text_and_object, object, text_and_clipart, large_object, four_objects, vertical_text, two_objects, and more. Use slide_get_layout to see all available layout names."
    )
    parameters: dict[str, Any] | None = {"type": "object", "properties": {"page": DRAW_PAGE_PROPERTY, "layout": {"type": "string", "description": "Layout name (e.g. 'blank', 'title', 'text_and_object')."}}, "required": ["layout"]}
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        wanted = kwargs["layout"].strip().lower()
        lid = layout_id(wanted)
        if lid is None:
            return unknown_layout_error(wanted)
        bridge = DrawBridge(ctx.doc, ctx=ctx.ctx)
        page, page_idx = bridge.resolve_page(kwargs.get("page"), active_page_index=ctx.active_page_index)
        editing = bridge.user_edits_text()
        used_dispatch = bridge.assign_layout_with_undo(page, page_idx, lid)
        if not used_dispatch:
            apply_slide_layout(page, lid)
        result: dict[str, Any] = {"status": "ok", "page": page_idx, "layout": layout_name(lid)}
        if editing:
            warnings = [str(_(SLIDE_TYPING_WARNING))]
            if not used_dispatch:
                warnings.append(str(_(SLIDE_TYPING_NO_UNDO_WARNING)))
            append_warnings(result, warnings)
        return result
