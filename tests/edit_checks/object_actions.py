# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Edits of shapes, pictures, charts, frames, forms and document properties, in Writer, Calc and Impress.

Each edit is written once; :class:`_Host` says where it goes (the Writer page, the first Calc
sheet, the fourth Impress slide, the second Draw page). Draw shares Impress's tools. The documents
are each app's basic document plus the objects from :func:`_add_objects`, and the targets
``writer-objects``, ``calc-objects``, ``impress-objects`` and ``draw-objects`` run them in
:mod:`tests.edit_checks.run`.

An action takes the topmost matching object. A new object goes on top, so that is usually what the
edit before it made. Draws come from the seed: small, normal and extreme values.
"""

from __future__ import annotations

import atexit
import math
import random
import tempfile
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from plugin.framework.uno_context import execute_dispatch
from plugin.tests.testing_utils import TestingFactory
from tests.edit_checks import impress, writer
from tests.edit_checks.calc_actions import CALC_TARGET
from tests.edit_checks.core import SAMPLE_TEXTS, Action, AppTarget, Call, CheckName
from tests.edit_checks.impress_actions import DRAW_TARGET, IMPRESS_TARGET
from tests.edit_checks.object_snapshot import Allow, ObjSnap, object_app
from tests.edit_checks.writer_types import Allowed as WriterAllowed

ObjAction = Action[ObjSnap, Allow]
ObjCall = Call[ObjSnap, Allow]
Obj = dict[str, Any]

_LENGTHS = (600, 3000, 9000)
_COLORS = ("#000001", "#3366CC", "#FFFFFF")
_FONT_SIZES = (6, 14, 48)
_SIZES_MM = (8.0, 40.0, 150.0)
_TOL = 3

# The apps whose tools take a page argument.
_SLIDES = ("impress", "draw")

# Kinds of edit that have no action here, with reasons.
LEFT_OUT: dict[str, str] = {
    "image_generate": "needs an external image model",
    "image_extract_structure": "needs an external vision model",
    "form_generate from a description": "needs a model to write the form",
    "image_insert header_first/footer_first": "needs different-first-page header setup, which page actions cover",
    "frame_insert/embedded_insert target full_document": "replaces the whole body, which apply_content actions cover",
}


# com.sun.star.text.TextContentAnchorType, in the order of the tools' anchor_type numbers.
_ANCHORS = ("AT_PARAGRAPH", "AS_CHARACTER", "AT_PAGE", "AT_FRAME", "AT_CHARACTER")
# The last part of each form control's service name. A text field keeps the old
# name "stardiv.one.form.component.Edit" (forms/source/inc/services.hxx:FRM_COMPONENT_EDIT).
_MODELS = {
    "checkbox": "CheckBox",
    "text": "Edit",
    "radio": "RadioButton",
    "date": "DateField",
    "combobox": "ComboBox",
    "listbox": "ListBox",
    "button": "CommandButton",
}


def _rgb(color: str) -> int:
    return int(color[1:], 16)


def _near(a: Any, b: Any, tol: int = _TOL) -> bool:
    return all(abs(x - y) <= tol for x, y in zip(a, b))


@dataclass(frozen=True)
class _Host:
    """Where an edit goes in one app."""

    app: str
    page: int

    @property
    def writer(self) -> bool:
        return self.app == "writer"

    def args(self, **extra: Any) -> dict[str, Any]:
        """Tool arguments plus the page on Draw and Impress (Writer and Calc use the active page and sheet)."""
        if self.app in _SLIDES:
            return {"page": self.page, **extra}
        return dict(extra)

    def objects(self, view: ObjSnap) -> dict[str, Obj]:
        return view["_objects"][self.page]

    def find(self, view: ObjSnap, *kinds: str) -> list[tuple[str, Obj]]:
        """Objects of *kinds* on the host page, in stacking order: the topmost is last."""
        return [(k, o) for k, o in self.objects(view).items() if o["kind"] in kinds]

    def last(self, view: ObjSnap, *kinds: str) -> tuple[str, Obj] | None:
        found = self.find(view, *kinds)
        return found[-1] if found else None

    def key(self, name: str) -> str:
        """The snapshot key of the host page's object *name*."""
        return f"{self.page}/{name}"

    def of(self, snap: ObjSnap, key: str) -> Obj:
        return self.objects(snap)[key]

    def body(self, replaced: int = 0, added: int = 0, parts: tuple[str, ...] = ()) -> Any:
        """The Writer allowance for body blocks and parts; other apps need none."""
        if not self.writer:
            return None
        return WriterAllowed(replaced=replaced, added=added, parts=frozenset(parts))


def _same_except(old: Obj, new: Obj, *named: str) -> bool:
    """True when the record *new* is *old* in every key the edit does not name."""
    skip = {*named, "_index", "app"}
    return {k: v for k, v in old.items() if k not in skip} == {k: v for k, v in new.items() if k not in skip}


def _turn(dx: float, dy: float, radians: float) -> tuple[float, float]:
    """The offset *dx*, *dy* turned counter-clockwise on a page whose y axis points down."""
    cos, sin = math.cos(radians), math.sin(radians)
    return cos * dx + sin * dy, -sin * dx + cos * dy


def _centre(host: _Host, obj: Obj) -> tuple[float, float]:
    """The centre of a preset or text box, which stays put when the shape turns about it."""
    (x, y), (w, h) = obj["pos"], obj["size"]
    angle = math.radians(obj["RotateAngle"] / 100)
    if host.writer:
        # ``pos`` is the top-left of the upright box around the turned shape.
        cos, sin = abs(math.cos(angle)), abs(math.sin(angle))
        return x + (cos * w + sin * h) / 2, y + (sin * w + cos * h) / 2
    # ``pos`` is the shape's own top-left corner, turned with it (plugin/draw/tree.py:shape_geometry).
    dx, dy = _turn(w / 2, h / 2, angle)
    return x + dx, y + dy


def _place(host: _Host, obj: Obj) -> tuple[float, float]:
    """Top-left of the unrotated box, which is what the tools' ``x`` and ``y`` mean."""
    if obj["kind"] not in ("preset", "textbox"):
        return obj["pos"]  # A line's angle only follows its end points.
    (cx, cy), (w, h) = _centre(host, obj), obj["size"]
    return cx - w / 2, cy - h / 2


def _asked(host: _Host, args: dict[str, Any], obj: Obj) -> bool:
    """True when the new object *obj* has the text, place, size and anchor that *args* asked for."""
    if "text" in args and obj.get("text", "").replace("\r", "") != args["text"]:
        return False
    if "points" in args:
        xs, ys = [p[0] for p in args["points"]], [p[1] for p in args["points"]]
        place, size = (min(xs), min(ys)), (max(xs) - min(xs), max(ys) - min(ys))
    elif "width" in args:
        place = (min(args["x"], args["x"] + args["width"]), min(args["y"], args["y"] + args["height"]))
        size = (abs(args["width"]), abs(args["height"]))
    else:
        place, size = None, None
    if size is not None:
        # A text box grows taller to fit its text. An object anchored as a character
        # sits in its line of text, so it has no place of its own to check.
        height = max(obj["size"][1], size[1]) if args.get("shape_type") == "text" else size[1]
        # Writer rounds to twips, and the place of a turned shape is computed from rounded values.
        tol = 2 * _TOL if obj["RotateAngle"] else _TOL
        placed = obj["AnchorType"] == "AS_CHARACTER" or _near(_place(host, obj), place, tol)
        if not (_near(obj["size"], (size[0], height)) and placed):
            return False
    for index, arg in enumerate(("width_mm", "height_mm")):
        if arg in args and abs(obj["size"][index] - args[arg] * 100) > 20:
            return False
    return "anchor_type" not in args or obj["AnchorType"] == _ANCHORS[args["anchor_type"]]


def _all_asked(host: _Host, asked: list[dict[str, Any]], new: list[Obj]) -> bool:
    return all(any(_asked(host, args, obj) for obj in new) for args in asked)


_HOSTS = {"writer": _Host("writer", 0), "calc": _Host("calc", 0), "impress": _Host("impress", 3), "draw": _Host("draw", 1)}


def _follow(host: _Host, view: ObjSnap, names: set[str]) -> set[tuple[str, str]]:
    """Geometry fields of connectors glued to shapes in *names*, which follow a move."""
    return {
        (key, field)
        for key, obj in host.find(view, "connector")
        if obj["start"] in names or obj["end"] in names
        for field in ("pos", "size", "adjust")
    }


def _action(name: str, tool: str, area: str, make: Callable[[ObjSnap, random.Random], ObjCall | None]) -> ObjAction:
    return Action(name=name, tool=tool, area=area, make=make)


def _new_keys(before: ObjSnap, after: ObjSnap, host: _Host) -> list[str]:
    old = host.objects(before)
    return [k for k in host.objects(after) if k not in old]


def _added(host: _Host, count: int, check: Callable[[list[Obj]], bool] | None = None) -> Callable[[ObjSnap, ObjSnap], bool]:
    def landed(before: ObjSnap, after: ObjSnap) -> bool:
        keys = _new_keys(before, after, host)
        if len(keys) != count:
            return False
        return check is None or check([host.objects(after)[k] for k in keys])

    return landed


# --- Shapes: create ---------------------------------------------------------


def _create_args(kind: str, rng: random.Random) -> dict[str, Any]:
    w, h = rng.choice(_LENGTHS), rng.choice(_LENGTHS)
    x, y = rng.randrange(500, 6000), rng.randrange(500, 6000)
    args: dict[str, Any] = {"action": "create", "x": x, "y": y, "width": w, "height": h}
    if kind == "preset":
        args["shape_type"] = rng.choice(("rectangle", "ellipse", "heart", "octagon"))
        args["text"] = rng.choice(SAMPLE_TEXTS)
    elif kind == "textbox":
        args["shape_type"] = "text"
        args["text"] = rng.choice(SAMPLE_TEXTS)
    elif kind == "line":
        args["shape_type"] = "line"
    elif kind == "connector":
        args["shape_type"] = "connector"
    else:
        for key in ("x", "y", "width", "height"):
            del args[key]
        args["shape_type"] = "polygon"
        args["points"] = [[x, y], [x + w, y], [x + w // 2, y + h]]
    return args


def _make_create(host: _Host, kind: str) -> ObjAction:
    def make(_view: ObjSnap, rng: random.Random) -> ObjCall:
        args = host.args(**_create_args(kind, rng))

        def check(new: list[Obj]) -> bool:
            right = new[0]["Type"] == args["shape_type"] if kind == "preset" else new[0]["kind"] == kind
            return right and _asked(host, args, new[0])

        return Call(args=args, allowed=Allow(new=1), landed=_added(host, 1, check))

    return _action(f"shape_create_{kind}", "shape_upsert", "shapes", make)


# --- Shapes: edit one property ----------------------------------------------

EditSpec = tuple[dict[str, Any], tuple[str, ...], Callable[[Obj, Obj], bool]]


def _shape_edit(
    host: _Host,
    name: str,
    kinds: tuple[str, ...],
    spec: Callable[[random.Random, Obj], EditSpec | None],
    *,
    follows: bool = False,
    types: tuple[str, ...] = (),
) -> ObjAction:
    """An edit of one property of one shape: *spec* gives the arguments, the changed fields and the check.

    *types* narrows the shapes to these custom shape presets.
    """

    def make(view: ObjSnap, rng: random.Random) -> ObjCall | None:
        matches = [(k, o) for k, o in host.find(view, *kinds) if not types or o["Type"] in types]
        if not matches:
            return None
        key, obj = matches[-1]
        built = spec(rng, obj)
        if built is None:
            return None
        extra, fields, check = built
        allowed = {(key, f) for f in fields}
        if follows:
            allowed |= _follow(host, view, {obj["name"]})
        return Call(
            args=host.args(action="edit", name=obj["name"], **extra),
            allowed=Allow(fields=frozenset(allowed)),
            landed=lambda _before, after: check(obj, host.of(after, key)),
        )

    return _action(name, "shape_upsert", "shapes", make)


def _spec_place_size(host: _Host) -> Callable[[random.Random, Obj], EditSpec]:
    def spec(rng: random.Random, _obj: Obj) -> EditSpec:
        place = {"x": rng.choice((0, 4000, 9000)), "y": rng.choice((0, 3000, 7000))}
        args = {**place, "width": rng.choice(_LENGTHS), "height": rng.choice(_LENGTHS)}
        return args, ("pos", "size", "adjust"), lambda _o, new: _asked(host, args, new)

    return spec


def _spec_end_points(host: _Host) -> Callable[[random.Random, Obj], EditSpec]:
    def spec(rng: random.Random, _obj: Obj) -> EditSpec:
        x, y = rng.randrange(500, 3000), rng.randrange(500, 3000)
        dx, dy = rng.choice(_LENGTHS), rng.choice((0, 2000, -400))
        args = {"points": [[x, y], [x + dx, y + dy]]}
        # RotateAngle of a line follows its end points.
        return args, ("pos", "size", "RotateAngle"), lambda _o, new: _asked(host, args, new)

    return spec


def _spec_text(rng: random.Random, obj: Obj) -> EditSpec:
    text = rng.choice(SAMPLE_TEXTS)
    fields = ("text", "size") if obj["kind"] == "textbox" else ("text",)
    return {"text": text}, fields, lambda _o, new: new["text"].replace("\r", "") == text


def _spec_fill(rng: random.Random, _obj: Obj) -> EditSpec:
    color = rng.choice(_COLORS)
    return {"fill_color": color}, ("FillColor", "FillStyle"), lambda _o, new: (new["FillStyle"], new["FillColor"]) == ("SOLID", _rgb(color))


def _spec_gradient(rng: random.Random, _obj: Obj) -> EditSpec:
    colors = list(_COLORS[: rng.choice((2, 3))])
    angle = rng.choice((0, 45, 270))
    return (
        {"gradient": colors, "gradient_angle": angle},
        ("FillStyle", "FillGradient", "FillColor"),
        lambda _o, new: (new["FillStyle"], new["FillGradient"]) == ("GRADIENT", (angle * 10 % 3600, tuple(map(_rgb, colors)))),
    )


def _spec_outline(rng: random.Random, _obj: Obj) -> EditSpec:
    color, width = rng.choice(_COLORS), rng.choice((35, 200, 1500))
    return (
        {"line_color": color, "line_width": width, "line_style": "solid"},
        ("LineColor", "LineWidth", "LineStyle"),
        # Writer keeps a text box's line width in twips, so it can read back 1/100 mm off.
        lambda _o, new: (new["LineColor"], new["LineStyle"]) == (_rgb(color), "SOLID") and _near((new["LineWidth"],), (width,)),
    )


def _spec_arrowheads(_rng: random.Random, obj: Obj) -> EditSpec:
    want = "none" if obj["LineEndName"] else "arrow"
    return (
        {"line_start": want, "line_end": want},
        ("LineStartName", "LineEndName"),
        lambda _o, new: bool(new["LineStartName"]) == bool(new["LineEndName"]) == (want == "arrow"),
    )


def _spec_font(rng: random.Random, _obj: Obj) -> EditSpec:
    size = rng.choice(_FONT_SIZES)
    return (
        {"font_name": "Liberation Serif", "font_size": size, "bold": True, "italic": True, "text_color": "#3366CC"},
        ("CharFontName", "CharHeight", "CharWeight", "CharPosture", "CharColor", "size"),
        lambda _o, new: (new["CharHeight"], new["CharFontName"], new["CharWeight"], new["CharPosture"], new["CharColor"])
        == (size, "Liberation Serif", 150.0, "ITALIC", _rgb("#3366CC")),
    )


def _spec_alignment(rng: random.Random, _obj: Obj) -> EditSpec:
    h, v = rng.choice(("left", "right")), rng.choice(("top", "bottom"))
    return (
        {"h_align": h, "v_align": v},
        ("TextHorizontalAdjust", "TextVerticalAdjust", "ParaAdjust"),
        # com.sun.star.style.ParagraphAdjust: LEFT 0, RIGHT 1.
        lambda _o, new: (new["TextVerticalAdjust"], new["ParaAdjust"]) == (v.upper(), ("left", "right").index(h)),
    )


def _spec_corner(rng: random.Random, _obj: Obj) -> EditSpec:
    radius = rng.choice((0, 300, 2000))

    def check(_old: Obj, new: Obj) -> bool:
        if not radius:
            return new["Type"] == "rectangle"
        # The radius becomes the preset's adjustment (plugin/draw/shapes.py:_apply_corner_radius).
        want = min(10800, round(21600 * radius / min(new["size"])))
        return new["Type"] == "round-rectangle" and abs(float(new["adjust"][0]) - want) <= 1

    return {"corner_radius": radius}, ("adjust", "CornerRadius", "Type"), check


def _spec_flip(_rng: random.Random, _obj: Obj) -> EditSpec:
    return {"flip_h": True}, ("MirroredX", "adjust"), lambda old, new: new.get("MirroredX") != old.get("MirroredX")


def _spec_rotate(host: _Host, about_point: bool) -> Callable[[random.Random, Obj], EditSpec | None]:
    def spec(rng: random.Random, obj: Obj) -> EditSpec | None:
        flips = bool(obj.get("MirroredX")) + bool(obj.get("MirroredY"))
        # The tool refuses rotation_origin on a flipped shape (plugin/draw/shapes.py).
        if about_point and flips:
            return None
        angle = rng.choice((30, 90, 180))
        extra: dict[str, Any] = {"rotation_angle": angle}
        if about_point:
            extra["rotation_origin"] = [rng.choice((0, 2000)), rng.choice((0, 2000))]
        # LibreOffice stores the angle of a shape flipped one way mirrored
        # (svx/source/svdraw/svdoashp.cxx:SdrObjCustomShape::NbcRotate).
        want = (360 - angle if flips == 1 else angle) * 100
        if obj["kind"] == "polygon":
            # A polygon's size and place are the upright box around its outline, which
            # changes shape and moves as it turns, so only the angle is checked.
            return extra, ("RotateAngle", "pos", "size"), lambda _o, new: new["RotateAngle"] == want

        def check(old: Obj, new: Obj) -> bool:
            if new["RotateAngle"] != want:
                return False
            cx, cy = _centre(host, old)
            ox, oy = extra.get("rotation_origin", (cx, cy))
            dx, dy = _turn(cx - ox, cy - oy, math.radians((new["RotateAngle"] - old["RotateAngle"]) / 100))
            return _near(_centre(host, new), (ox + dx, oy + dy))

        return extra, ("RotateAngle", "pos"), check

    return spec


def _make_stack(host: _Host, where: str) -> ObjAction:
    def make(view: ObjSnap, rng: random.Random) -> ObjCall | None:
        found = host.find(view, "preset", "textbox", "polygon")
        if len(found) < 2:
            return None
        key, obj = found[-1] if where == "back" else found[0]

        def landed(_before: ObjSnap, after: ObjSnap) -> bool:
            order = list(host.objects(after))
            return order[0] == key if where == "back" else order[-1] == key

        z: Any = 0 if where == "back" and rng.random() < 0.5 and not host.writer else where
        return Call(
            args=host.args(action="edit", name=obj["name"], z=z),
            allowed=Allow(reorder=True),
            landed=landed,
        )

    return _action(f"shape_stack_{where}", "shape_upsert", "shapes", make)


def _make_rename(host: _Host) -> ObjAction:
    def make(view: ObjSnap, rng: random.Random) -> ObjCall | None:
        found = host.last(view, "preset", "textbox", "polygon", "line")
        if found is None:
            return None
        key, obj = found
        new_name = f"Renamed {rng.randrange(100, 999)}"
        glued = {(k, end) for k, c in host.find(view, "connector") for end in ("start", "end") if c[end] == obj["name"]}

        def landed(before: ObjSnap, after: ObjSnap) -> bool:
            got = host.objects(after).get(host.key(new_name))
            return got is not None and _same_except(obj, got, "name")

        return Call(
            args=host.args(action="edit", index=obj["_index"], name=new_name),
            allowed=Allow(new=1, gone=frozenset({key}), fields=frozenset(glued)),
            landed=landed,
        )

    return _action("shape_rename", "shape_upsert", "shapes", make)


def _make_group_child(host: _Host) -> ObjAction:
    def make(view: ObjSnap, rng: random.Random) -> ObjCall | None:
        found = host.last(view, "group")
        if found is None:
            return None
        key, obj = found
        color = rng.choice(_COLORS)

        def landed(_before: ObjSnap, after: ObjSnap) -> bool:
            children = host.of(after, key)["children"]
            first = obj["children"][0]
            if children[0]["FillColor"] != _rgb(color) or children[1:] != obj["children"][1:]:
                return False
            return _same_except(first, children[0], "FillColor", "FillStyle")

        return Call(
            args=host.args(action="edit", index=f"{obj['_index']}.0", fill_color=color),
            allowed=Allow(fields=frozenset({(key, "children")})),
            landed=landed,
        )

    return _action("shape_edit_in_group", "shape_upsert", "shapes", make)


# --- Shapes: several at once ------------------------------------------------


def _many(host: _Host, mode: str) -> ObjAction:
    """``shape_upsert_many``: creates only, edits mixed with creates, or one item failing after good ones."""

    def make(view: ObjSnap, rng: random.Random) -> ObjCall | None:
        found = host.last(view, "preset", "textbox")
        if found is None:
            return None
        key, obj = found
        count = rng.choice((2, 3, 8))
        creates = [_create_args(rng.choice(("preset", "textbox", "line")), rng) for _idx in range(count)]
        color = rng.choice(_COLORS)
        edit = {"action": "edit", "name": obj["name"], "fill_color": color}
        fields = frozenset({(key, "FillColor"), (key, "FillStyle")})

        def edited(after: ObjSnap) -> bool:
            got = host.of(after, key)
            return (got["FillStyle"], got["FillColor"]) == ("SOLID", _rgb(color))

        if mode == "create":
            check = _added(host, count, lambda new: _all_asked(host, creates, new))
            return Call(args=host.args(shapes=creates), allowed=Allow(new=count), landed=check)
        if mode == "mixed":
            return Call(
                args=host.args(shapes=[*creates, edit]),
                allowed=Allow(new=count, fields=fields),
                landed=lambda before, after: _added(host, count, lambda new: _all_asked(host, creates, new))(before, after)
                and edited(after),
            )
        missing = {"action": "edit", "name": "NoSuchShape", "text": "x"}
        return Call(
            args=host.args(shapes=[edit, *creates, missing]),
            allowed=Allow(fields=fields),
            landed=lambda before, after: not _new_keys(before, after, host) and edited(after),
            expect_refused=True,
            partial=True,
        )

    return _action(f"shape_many_{mode}", "shape_upsert_many", "shapes", make)


def _make_connect(host: _Host) -> ObjAction:
    def make(view: ObjSnap, _rng: random.Random) -> ObjCall | None:
        found = host.find(view, "preset", "textbox")
        if len(found) < 2:
            return None
        start, end = found[-2][1]["name"], found[-1][1]["name"]
        return Call(
            args=host.args(start=start, end=end),
            allowed=Allow(new=1),
            landed=_added(host, 1, lambda new: (new[0]["start"], new[0]["end"]) == (start, end)),
        )

    return _action("shape_connect", "shape_connect", "shapes", make)


def _make_diagram(host: _Host, layout: str) -> ObjAction:
    def make(_view: ObjSnap, rng: random.Random) -> ObjCall:
        count = rng.choice((2, 3, 6))
        nodes = [{"id": f"n{i}", "text": rng.choice(SAMPLE_TEXTS)} for i in range(count)]
        if layout == "custom":
            for i, node in enumerate(nodes):
                node.update(x=1000 + i * 2500, y=1000 + (i % 2) * 2500, width=2000, height=1500)
        links = [{"from": f"n{i}", "to": f"n{i + 1}"} for i in range(count - 1)]
        total = count + len(links)
        texts = {node["id"]: node["text"] for node in nodes}
        # Node texts can repeat, so the glued pairs are compared as a sorted list.
        joined = sorted(((texts[link["from"]], texts[link["to"]]) for link in links), key=repr)

        def check(new: list[Obj]) -> bool:
            by_name = {o["name"]: o.get("text", "").replace("\r", "") for o in new}
            ends = [(by_name.get(o["start"]), by_name.get(o["end"])) for o in new if o["kind"] == "connector"]
            return sorted(ends, key=repr) == joined and _all_asked(host, nodes, new)

        return Call(
            args=host.args(layout=layout, nodes=nodes, connections=links),
            allowed=Allow(new=total),
            landed=_added(host, total, check),
        )

    return _action(f"shape_diagram_{layout}", "shape_create_diagram", "shapes", make)


def _unconnected(host: _Host, view: ObjSnap, *kinds: str) -> list[tuple[str, Obj]]:
    glued = {c[end] for _k, c in host.find(view, "connector") for end in ("start", "end")}
    return [(k, o) for k, o in host.find(view, *kinds) if o["name"] not in glued]


def _same_objects(got: list[Obj], want: list[Obj]) -> bool:
    """True when *got* is *want* by name, with the same looks and places (within the unit rounding)."""
    if sorted(o["name"] for o in got) != sorted(o["name"] for o in want):
        return False
    by_name = {o["name"]: o for o in got}
    for obj in want:
        other = by_name[obj["name"]]
        # A group's members have no app record of their own.
        for field in (obj.keys() | other.keys()) - {"_index", "app"}:
            left, right = obj.get(field), other.get(field)
            if field in ("pos", "size"):
                if not _near(left, right):
                    return False
            elif left != right:
                return False
    return True


def _make_group(host: _Host) -> ObjAction:
    def make(view: ObjSnap, _rng: random.Random) -> ObjCall | None:
        found = _unconnected(host, view, "preset", "textbox", "polygon")
        if len(found) < 2:
            return None
        picked = found[-2:]

        def check(new: list[Obj]) -> bool:
            # The members keep their places and looks.
            return new[0]["kind"] == "group" and _same_objects(new[0]["children"], [o for _k, o in picked])

        return Call(
            args=host.args(indices=[o["name"] for _k, o in picked], name="Grouped"),
            allowed=Allow(new=1, gone=frozenset(k for k, _o in picked), reorder=True),
            landed=_added(host, 1, check),
        )

    return _action("shape_group", "shape_group", "shapes", make)


def _make_ungroup(host: _Host) -> ObjAction:
    def make(view: ObjSnap, _rng: random.Random) -> ObjCall | None:
        found = host.last(view, "group")
        if found is None:
            return None
        key, obj = found
        children = obj["children"]

        def check(new: list[Obj]) -> bool:
            return _same_objects(new, children)

        return Call(
            args=host.args(name=obj["name"]),
            allowed=Allow(new=len(children), gone=frozenset({key}), reorder=True),
            landed=_added(host, len(children), check),
        )

    return _action("shape_ungroup", "shape_ungroup", "shapes", make)


def _layout_targets(host: _Host, view: ObjSnap, count: int) -> list[tuple[str, Obj]]:
    found = host.find(view, "preset", "textbox", "polygon")
    return found[-count:] if len(found) >= count else []


def _kept_axis(host: _Host, before: ObjSnap, after: ObjSnap, keys: list[str], axis: int) -> bool:
    """True when no object in *keys* moved along *axis*."""
    return all(abs(host.of(after, k)["pos"][axis] - host.of(before, k)["pos"][axis]) <= _TOL for k in keys)


def _make_align(host: _Host, alignment: str) -> ObjAction:
    horizontal = alignment in ("left", "center_horizontal", "right")
    share = {"left": 0.0, "top": 0.0, "center_horizontal": 0.5, "center_vertical": 0.5, "right": 1.0, "bottom": 1.0}[alignment]

    def edge(obj: Obj) -> float:
        axis = 0 if horizontal else 1
        return obj["pos"][axis] + share * obj["size"][axis]

    def make(view: ObjSnap, rng: random.Random) -> ObjCall | None:
        picked = _layout_targets(host, view, rng.choice((2, 3)))
        if not picked:
            return None
        names = {o["name"] for _k, o in picked}
        fields = {(k, "pos") for k, _o in picked} | _follow(host, view, names)

        def landed(before: ObjSnap, after: ObjSnap) -> bool:
            edges = [edge(host.of(after, k)) for k, _o in picked]
            keys = [k for k, _o in picked]
            return max(edges) - min(edges) <= _TOL and _kept_axis(host, before, after, keys, 1 if horizontal else 0)

        return Call(
            args=host.args(indices=[o["name"] for _k, o in picked], alignment=alignment),
            allowed=Allow(fields=frozenset(fields)),
            landed=landed,
        )

    return _action(f"shape_align_{alignment}", "shape_align", "shapes", make)


def _make_distribute(host: _Host, axis: str) -> ObjAction:
    index = 0 if axis == "horizontal" else 1

    def make(view: ObjSnap, _rng: random.Random) -> ObjCall | None:
        picked = _layout_targets(host, view, 3)
        if not picked:
            return None
        names = {o["name"] for _k, o in picked}
        fields = {(k, "pos") for k, _o in picked} | _follow(host, view, names)

        def landed(before: ObjSnap, after: ObjSnap) -> bool:
            if not _kept_axis(host, before, after, [k for k, _o in picked], 1 - index):
                return False
            boxes = sorted(
                ((host.of(after, k)["pos"][index], host.of(after, k)["size"][index]) for k, _o in picked),
            )
            gaps = [b[0] - (a[0] + a[1]) for a, b in zip(boxes, boxes[1:])]
            return max(gaps) - min(gaps) <= 2 * _TOL

        return Call(
            args=host.args(indices=[o["name"] for _k, o in picked], axis=axis),
            allowed=Allow(fields=frozenset(fields)),
            landed=landed,
        )

    return _action(f"shape_distribute_{axis}", "shape_distribute", "shapes", make)


def _unglued_fields(host: _Host, view: ObjSnap, names: set[str]) -> set[tuple[str, str]]:
    """Connector fields that change when the shapes in *names* go away: the glue and the geometry."""
    return _follow(host, view, names) | {
        (k, end) for k, c in host.find(view, "connector") for end in ("start", "end") if c[end] in names
    }


def _make_delete(host: _Host, how: str) -> ObjAction:
    def make(view: ObjSnap, rng: random.Random) -> ObjCall | None:
        if how == "in_group":
            found = host.last(view, "group")
            if found is None:
                return None
            key, obj = found
            keep = obj["children"][:-1]

            def landed_member(_b: ObjSnap, after: ObjSnap) -> bool:
                return host.of(after, key)["children"] == keep

            return Call(
                args=host.args(index=f"{obj['_index']}.{len(keep)}"),
                allowed=Allow(fields=frozenset({(key, "children"), (key, "pos"), (key, "size")})),
                landed=landed_member,
                # SvxShapeGroup::remove (svx/source/unodraw/unoshap2.cxx) records no undo step.
                expect_undo=False,
            )
        found = host.find(view, "preset", "textbox", "polygon", "line")
        if len(found) < 2:
            return None
        picked = found[-2:] if how == "list" else found[-1:]
        if how == "pattern":
            args: dict[str, Any] = {"match": picked[0][1]["name"][:-1] + "?"}
            picked = [(k, o) for k, o in host.objects(view).items() if fnmatchcase(o["name"], args["match"])]
        elif how == "list":
            args = {"indices": [o["name"] for _k, o in picked]}
        else:
            args = {"name": picked[0][1]["name"]}
        names = {o["name"] for _k, o in picked}
        gone = frozenset(k for k, _o in picked)
        return Call(
            args=host.args(**args),
            allowed=Allow(gone=gone, fields=frozenset(_unglued_fields(host, view, names))),
            landed=lambda _b, after: not (gone & set(host.objects(after))),
        )

    tool = "shape_delete_many" if how in ("list", "pattern") else "shape_delete"
    return _action(f"shape_delete_{how}", tool, "shapes", make)


def _make_fill_fields(host: _Host, what: str) -> ObjAction:
    def make(view: ObjSnap, rng: random.Random) -> ObjCall | None:
        kind = "textbox" if what == "textboxes" else "control"
        found = [(k, o) for k, o in host.find(view, kind) if kind == "textbox" or "text" in o["control"]]
        if not found:
            return None
        picked = found[-2:]
        values = [f"{rng.choice(SAMPLE_TEXTS).splitlines()[0]} {rng.randrange(10, 99)}" for _idx in picked]
        fields = [{"name": o["name"], "value": v} for (_k, o), v in zip(picked, values)]
        allowed = {(k, f) for k, _o in picked for f in (("text", "size") if kind == "textbox" else ("control", "text"))}

        def landed(_before: ObjSnap, after: ObjSnap) -> bool:
            got = [host.of(after, k) for k, _o in picked]
            texts = [o["text"] if kind == "textbox" else o["control"]["text"] for o in got]
            return texts == values

        return Call(args=host.args(fields=fields), allowed=Allow(fields=frozenset(allowed)), landed=landed)

    return _action(f"shape_fill_{what}", "shape_fill_fields", "shapes", make)


# --- Charts -----------------------------------------------------------------


def _charts(view: ObjSnap) -> list[tuple[int, str, Obj]]:
    return [(page, k, o) for page, objs in enumerate(view["_objects"]) for k, o in objs.items() if o["kind"] == "chart"]


def _chart_table(rng: random.Random) -> tuple[list[str], list[list[Any]]]:
    series = rng.choice((1, 2))
    count = rng.choice((2, 3, 12))
    headers = ["Month", "Sales", "Costs"][: series + 1]
    rows = [[f"M{i}", *(rng.choice((0, 7, 1000000)) for _s in range(series))] for i in range(count)]
    return headers, rows


# The diagram service each chart_type gives; bar and column differ only in direction.
_DIAGRAMS = {"bar": "BarDiagram", "column": "BarDiagram", "line": "LineDiagram", "pie": "PieDiagram", "area": "AreaDiagram"}


def _chart_holds(chart: Obj, headers: list[str], rows: list[list[Any]]) -> bool:
    return (
        chart["row_descriptions"] == tuple(row[0] for row in rows)
        and chart["col_descriptions"] == tuple(headers[1:])
        and chart["data"] == tuple(tuple(row[1:]) for row in rows)
    )


def _chart_create(host: _Host) -> ObjAction:
    def make(_view: ObjSnap, rng: random.Random) -> ObjCall:
        chart_type = rng.choice(("bar", "column", "line", "pie"))
        args: dict[str, Any] = {"chart_type": chart_type, "title": rng.choice(SAMPLE_TEXTS).splitlines()[0]}
        if host.app == "calc":
            args["data_range"] = "Sales.A1:B4"
        else:
            args["headers"], args["rows"] = _chart_table(rng)

        def check(new: list[Obj]) -> bool:
            chart = new[0].get("chart")
            if chart is None or _DIAGRAMS[chart_type] not in chart["diagram_type"]:
                return False
            if chart["titles"]["main"] != args["title"]:
                return False
            if host.app == "calc":
                return len(chart["row_descriptions"]) == 3 and len(chart["col_descriptions"]) == 1
            return _chart_holds(chart, args["headers"], args["rows"])

        allowed = Allow(new=1, base=host.body(replaced=1, added=1))
        return Call(args=host.args(**args), allowed=allowed, landed=_added(host, 1, check))

    return _action("chart_create", "chart_upsert", "charts", make)


# The arguments, the chart record keys they name, and the check of the new record.
ChartSpec = tuple[dict[str, Any], tuple[str, ...], Callable[[Obj, Obj], bool]]


def _chart_edit(host: _Host, name: str, spec: Callable[[random.Random, Obj], ChartSpec]) -> ObjAction:
    """An edit of one part of the newest chart; *spec* gives the arguments, named keys and the check."""

    def make(view: ObjSnap, rng: random.Random) -> ObjCall | None:
        charts = _charts(view)
        if not charts:
            return None
        page, key, obj = charts[-1]
        extra, named, check = spec(rng, obj["chart"])
        args: dict[str, Any] = {"name": obj["name"], **extra}
        if host.app in _SLIDES:
            args["page"] = page

        def landed(_before: ObjSnap, after: ObjSnap) -> bool:
            chart = after["_objects"][page][key]["chart"]
            return check(obj["chart"], chart) and _same_except(obj["chart"], chart, *named)

        return Call(args=args, allowed=Allow(fields=frozenset({(key, "chart"), (key, "ranges")})), landed=landed)

    return _action(f"chart_{name}", "chart_upsert", "charts", make)


def _chart_data(app: str) -> Callable[[random.Random, Obj], ChartSpec]:
    # A new number of series changes the number of series colours.
    named = ("data", "row_descriptions", "col_descriptions", "colors")

    def spec(rng: random.Random, _chart: Obj) -> ChartSpec:
        if app == "calc":
            return {"data_range": "Sales.A1:C4"}, named, lambda _old, new: len(new["col_descriptions"]) == 2
        headers, rows = _chart_table(rng)
        return {"headers": headers, "rows": rows}, named, lambda _old, new: _chart_holds(new, headers, rows)

    return spec


def _chart_type(rng: random.Random, chart: Obj) -> ChartSpec:
    choice = rng.choice([k for k in ("pie", "line", "area", "bar") if _DIAGRAMS[k] not in chart["diagram_type"]])
    return {"chart_type": choice}, ("diagram_type",), lambda _old, new: _DIAGRAMS[choice] in new["diagram_type"]


def _chart_titles(rng: random.Random, _chart: Obj) -> ChartSpec:
    title, x_title = f"T{rng.randrange(100)}", rng.choice(SAMPLE_TEXTS).splitlines()[0]
    extra = {"title": title, "subtitle": "Sub", "x_axis_title": x_title, "y_axis_title": "Y"}
    return extra, ("titles",), lambda _old, new: new["titles"] == {"main": title, "sub": "Sub", "x": x_title, "y": "Y"}


def _chart_legend(rng: random.Random, chart: Obj) -> ChartSpec:
    current = chart["legend"] if chart["has_legend"] else "NONE"
    position = rng.choice([p for p in ("none", "top", "bottom", "left", "right") if p.upper() != current])
    want = None if position == "none" else position.upper()
    return {"legend_position": position}, ("has_legend", "legend"), lambda _old, new: new["legend"] == want


def _chart_colors(rng: random.Random, _chart: Obj) -> ChartSpec:
    color = rng.choice(_COLORS)
    return {"colors": [color]}, ("colors",), lambda old, new: new["colors"] == (_rgb(color), *old["colors"][1:])


def _chart_background(rng: random.Random, _chart: Obj) -> ChartSpec:
    color = rng.choice(_COLORS)
    return {"bg_color": color}, ("background",), lambda _old, new: new["background"] == _rgb(color)


def _chart_flag(arg: str, key: str) -> Callable[[random.Random, Obj], ChartSpec]:
    def spec(_rng: random.Random, chart: Obj) -> ChartSpec:
        want = not chart[key]
        return {arg: want}, (key,), lambda _old, new: new[key] == want

    return spec


def _make_chart_delete(host: _Host) -> ObjAction:
    def make(view: ObjSnap, _rng: random.Random) -> ObjCall | None:
        charts = _charts(view)
        if not charts:
            return None
        page, key, obj = charts[-1]
        args: dict[str, Any] = {"name": obj["name"]}
        if host.app in _SLIDES:
            args["page"] = page
        return Call(
            args=args,
            allowed=Allow(gone=frozenset({key}), base=host.body(replaced=1, added=1)),
            landed=lambda _b, after: key not in after["_objects"][page],
        )

    return _action("chart_delete", "chart_delete", "charts", make)


# --- Pictures ---------------------------------------------------------------

_PNG_TMP: tempfile.TemporaryDirectory[str] | None = None


def _tmp_dir() -> Path:
    global _PNG_TMP
    if _PNG_TMP is None:
        _PNG_TMP = tempfile.TemporaryDirectory(prefix="wa_edit_checks_obj_")
        atexit.register(_PNG_TMP.cleanup)
    return Path(_PNG_TMP.name)


def _png(width: int, height: int) -> str:
    path = _tmp_dir() / f"p{width}x{height}.png"
    path.write_bytes(impress.tiny_png_bytes(width, height))
    return str(path)


def _make_image_insert(host: _Host, where: str) -> ObjAction:
    def make(view: ObjSnap, rng: random.Random) -> ObjCall:
        w, h = rng.choice(((4, 4), (60, 30), (400, 50)))
        args: dict[str, Any] = {"path": _png(w, h), "width_mm": rng.choice(_SIZES_MM[:2])}
        replaced, parts = 1, ()
        moved: set[tuple[str, str]] = set()
        if where == "paragraph":
            args["paragraph"] = 1
        elif where in ("header", "footer"):
            args["target"] = where
            # The picture must go to that region and leave the body text alone.
            replaced, parts = 0, (where, "page")
            # A taller header or footer moves the text, and the connectors laid out with it.
            moved = {(k, "pos") for k, _o in host.find(view, "connector")}
        return Call(
            args=host.args(**args),
            allowed=Allow(new=1, fields=frozenset(moved), base=host.body(replaced=replaced, parts=parts)),
            landed=_added(
                host,
                1,
                lambda new: new[0]["picture"]["pixel_size"] == (w, h) and abs(new[0]["size"][0] - args["width_mm"] * 100) <= 20,
            ),
        )

    return _action(f"image_insert_{where}", "image_insert", "images", make)


ImageSpec = tuple[dict[str, Any], tuple[str, ...], Callable[[Obj, Obj], bool]]


def _image_edit(host: _Host, name: str, spec: Callable[[random.Random, Obj], ImageSpec], tool: str = "image_set_properties") -> ObjAction:
    """A change to the newest picture: *spec* gives the arguments, changed fields and check."""

    def make(view: ObjSnap, rng: random.Random) -> ObjCall | None:
        found = host.last(view, "picture")
        if found is None:
            return None
        key, obj = found
        extra, fields, check = spec(rng, obj)
        return Call(
            args={"name": obj["name"], **extra},
            allowed=Allow(fields=frozenset((key, f) for f in fields), base=host.body(replaced=1)),
            landed=lambda _before, after: check(obj, host.of(after, key)),
        )

    return _action(f"image_{name}", tool, "images", make)


def _image_replace(with_size: bool) -> Callable[[random.Random, Obj], ImageSpec]:
    def spec(rng: random.Random, _obj: Obj) -> ImageSpec:
        w, h = rng.choice(((8, 16), (90, 20)))
        extra: dict[str, Any] = {"path": _png(w, h)}
        fields = ["picture", "GraphicCrop"]
        if with_size:
            extra["width_mm"] = rng.choice(_SIZES_MM[:2])
            fields += ["size"]

        def check(_old: Obj, new: Obj) -> bool:
            sized = not with_size or abs(new["size"][0] - extra["width_mm"] * 100) <= 20
            return sized and new["picture"]["pixel_size"] == (w, h)

        return extra, tuple(fields), check

    return spec


def _image_size(rng: random.Random, _obj: Obj) -> ImageSpec:
    w, h = rng.choice(_SIZES_MM), rng.choice(_SIZES_MM[:2])
    return (
        {"width_mm": w, "height_mm": h},
        ("size",),
        lambda _o, new: _near(new["size"], (int(w * 100), int(h * 100))),
    )


def _image_alt(rng: random.Random, _obj: Obj) -> ImageSpec:
    text = rng.choice(SAMPLE_TEXTS)
    return (
        {"title": "Alt title", "description": text},
        ("Title", "Description"),
        lambda _o, new: (new["Title"], new["Description"].replace("\r", "")) == ("Alt title", text),
    )


def _image_crop_prop(rng: random.Random, _obj: Obj) -> ImageSpec:
    mm = rng.choice((0.5, 2.0))
    return (
        {"crop_left_mm": mm, "crop_top_mm": mm},
        ("GraphicCrop",),
        # (left, top, right, bottom); Writer can read a length back 1/100 mm off.
        lambda _o, new: _near(new["GraphicCrop"], (int(mm * 100), int(mm * 100), 0, 0)),
    )


def _image_anchor(rng: random.Random, obj: Obj) -> ImageSpec:
    # AT_PARAGRAPH 0, AS_CHARACTER 1, AT_CHARACTER 4 (com.sun.star.text.TextContentAnchorType).
    names = {0: "AT_PARAGRAPH", 1: "AS_CHARACTER", 4: "AT_CHARACTER"}
    value = rng.choice([v for v, n in names.items() if n != obj["AnchorType"]])
    return (
        {"anchor_type": value},
        ("AnchorType", "HoriOrient", "VertOrient", "pos"),
        lambda _o, new: new["AnchorType"] == names[value],
    )


def _image_align(rng: random.Random, obj: Obj) -> ImageSpec:
    value = rng.choice(("left", "center", "right"))
    args: dict[str, Any] = {"hori_orient": value}
    fields: tuple[str, ...] = ("HoriOrient",)
    if obj["AnchorType"] == "AS_CHARACTER":
        # A picture in a line of text moves only once it is anchored to the paragraph (0).
        args["anchor_type"] = 0
        fields += ("AnchorType", "VertOrient", "pos")
    # com.sun.star.text.HoriOrientation RIGHT 1, CENTER 2, LEFT 3 (offapi HoriOrientation.idl).
    want = {"right": 1, "center": 2, "left": 3}[value]
    return args, fields, lambda _old, new: new["HoriOrient"] == want


def _image_crop_tool(rng: random.Random, _obj: Obj) -> ImageSpec:
    box = rng.choice(([10, 10, 80, 80], [0, 0, 100, 50]))

    def check(old: Obj, new: Obj) -> bool:
        # The picture keeps its width and takes the height of the cut-out region.
        width, (w, h) = old["size"][0], new["picture"]["pixel_size"]
        return new["picture"]["hash"] != old["picture"]["hash"] and _near(new["size"], (width, width * h / w))

    return {"crop_box": box, "units": "percent"}, ("picture", "GraphicCrop", "size"), check


def _image_highlight(rng: random.Random, _obj: Obj) -> ImageSpec:
    style = rng.choice(("highlight", "box", "underline"))
    return (
        {"highlights": [{"box": [10, 10, 50, 50], "style": style}], "units": "percent"},
        ("picture", "GraphicCrop"),
        lambda old, new: new["picture"]["hash"] != old["picture"]["hash"],
    )


def _make_image_delete(host: _Host) -> ObjAction:
    def make(view: ObjSnap, _rng: random.Random) -> ObjCall | None:
        found = host.last(view, "picture")
        if found is None:
            return None
        key, obj = found
        return Call(
            args={"name": obj["name"]},
            allowed=Allow(gone=frozenset({key}), base=host.body(replaced=1)),
            landed=lambda _b, after: key not in host.objects(after),
        )

    return _action("image_delete", "image_delete", "images", make)


# --- Frames, embedded objects, formulas (Writer and Impress) ----------------


def _make_frame_insert(host: _Host, where: str) -> ObjAction:
    anchors = {"paragraph": 0, "inline": 1, "page": 2, "in_frame": 3, "character": 4}

    def make(view: ObjSnap, rng: random.Random) -> ObjCall | None:
        name = f"Frame{where.capitalize()}{rng.randrange(100)}"
        args: dict[str, Any] = {
            "name": name,
            "text": rng.choice(SAMPLE_TEXTS),
            "width_mm": rng.choice(_SIZES_MM[:2]),
            "height_mm": rng.choice(_SIZES_MM[:2]),
            "anchor_type": anchors.get(where, 0),
        }
        # A new frame shows in the paragraph that holds its anchor, so that one block changes.
        added = 0
        fields: set[tuple[str, str]] = set()
        if where == "in_frame":
            caption = host.key("CaptionFrame")
            if caption not in host.objects(view):
                return None
            args.update(target="search", old_content="Frame caption")
            fields = {(caption, "text"), (caption, "size"), (caption, "pos")}
        elif where == "found_text":
            args.update(target="search", old_content="Inline logo sits here.")
        elif where not in anchors:
            args["target"] = where
            added = 1 if where in ("beginning", "end") else 0

        def landed(before: ObjSnap, after: ObjSnap) -> bool:
            frame = host.objects(after).get(host.key(name))
            return frame is not None and host.key(name) not in host.objects(before) and _asked(host, args, frame)

        allowed = Allow(new=1, fields=frozenset(fields), base=host.body(replaced=1, added=added))
        return Call(args=args, allowed=allowed, landed=landed)

    return _action(f"frame_insert_{where}", "frame_insert", "frames", make)


def _frame_edit(host: _Host, name: str, spec: Callable[[random.Random, Obj], tuple[dict[str, Any], tuple[str, ...], Callable[[Obj, Obj], bool]]]) -> ObjAction:
    def make(view: ObjSnap, rng: random.Random) -> ObjCall | None:
        found = host.last(view, "frame")
        if found is None:
            return None
        key, obj = found
        extra, fields, check = spec(rng, obj)
        return Call(
            args={"name": obj["name"], **extra},
            allowed=Allow(fields=frozenset((key, f) for f in fields), base=host.body(replaced=1)),
            landed=lambda _before, after: check(obj, host.of(after, key)),
        )

    return _action(f"frame_{name}", "frame_set_properties", "frames", make)


def _frame_size(rng: random.Random, _obj: Obj) -> tuple[dict[str, Any], tuple[str, ...], Callable[[Obj, Obj], bool]]:
    w, h = rng.choice(_SIZES_MM), rng.choice(_SIZES_MM[:2])
    return {"width_mm": w, "height_mm": h}, ("size",), lambda _o, new: _near(new["size"], (int(w * 100), int(h * 100)), 20)


def _frame_anchor(rng: random.Random, obj: Obj) -> tuple[dict[str, Any], tuple[str, ...], Callable[[Obj, Obj], bool]]:
    names = {0: "AT_PARAGRAPH", 1: "AS_CHARACTER", 4: "AT_CHARACTER"}
    value = rng.choice([v for v, n in names.items() if n != obj["AnchorType"]])
    return {"anchor_type": value}, ("AnchorType", "HoriOrient", "VertOrient"), lambda _o, new: new["AnchorType"] == names[value]


def _frame_align(rng: random.Random, obj: Obj) -> tuple[dict[str, Any], tuple[str, ...], Callable[[Obj, Obj], bool]]:
    # com.sun.star.text.HoriOrientation RIGHT 1, CENTER 2, LEFT 3 (offapi HoriOrientation.idl).
    value = rng.choice([v for v in (1, 2, 3) if v != obj["HoriOrient"]])
    return {"hori_orient": value}, ("HoriOrient",), lambda _o, new: new["HoriOrient"] == value


def _make_frame_delete(host: _Host) -> ObjAction:
    def make(view: ObjSnap, _rng: random.Random) -> ObjCall | None:
        found = host.last(view, "frame")
        if found is None:
            return None
        key, obj = found
        return Call(
            args={"name": obj["name"]},
            allowed=Allow(gone=frozenset({key}), base=host.body(replaced=1)),
            landed=lambda _b, after: key not in host.objects(after),
        )

    return _action("frame_delete", "frame_delete", "frames", make)


def _make_embedded(host: _Host, mode: str) -> ObjAction:
    def make(_view: ObjSnap, rng: random.Random) -> ObjCall:
        name = f"Sheet{rng.randrange(1000)}"
        args: dict[str, Any] = {"object_type": "spreadsheet", "name": name, "target": "end"}
        rows: list[list[Any]] = []
        if mode == "data":
            rows = [["Item", "Qty"], [rng.choice(SAMPLE_TEXTS).splitlines()[0], rng.choice((0, 5, 10**9))]]
            args["data"] = rows

        def landed(_b: ObjSnap, after: ObjSnap) -> bool:
            got = host.objects(after).get(host.key(name))
            if got is None:
                return False
            return not rows or got["cells"] == tuple(tuple(str(v) for v in row) for row in rows)

        # The sheet goes into the last paragraph or into a new one after it.
        return Call(args=args, allowed=Allow(new=1, base=host.body(replaced=1, added=1)), landed=landed)

    return _action(f"embedded_insert_{mode}", "embedded_insert", "embedded", make)


_FORMULAS = {
    "latex": (r"\frac{a}{b}", r"E = mc^2", r"\sum_{i=1}^{100} i^2"),
    "mathml": (
        '<math xmlns="http://www.w3.org/1998/Math/MathML"><mi>x</mi><mo>+</mo><mn>1</mn></math>',
        '<math xmlns="http://www.w3.org/1998/Math/MathML"><msup><mi>e</mi><mn>2</mn></msup></math>',
    ),
}


def _make_math(host: _Host, kind: str) -> ObjAction:
    def make(_view: ObjSnap, rng: random.Random) -> ObjCall:
        x, y = rng.randrange(1000, 8000), rng.randrange(1000, 6000)
        return Call(
            args={"formula_type": kind, "formula": rng.choice(_FORMULAS[kind]), "page": host.page, "x": x, "y": y},
            allowed=Allow(new=1),
            landed=_added(host, 1, lambda new: bool(new[0].get("formula")) and new[0]["pos"] == (x, y)),
        )

    return _action(f"math_insert_{kind}", "math_insert", "math", make)


# --- Forms ------------------------------------------------------------------


def _control_args(rng: random.Random, name: str, control: str) -> dict[str, Any]:
    args: dict[str, Any] = {"control": control, "name": name, "label": rng.choice(SAMPLE_TEXTS).splitlines()[0]}
    if control in ("listbox", "combobox"):
        args["items"] = [f"Item {i}" for i in range(rng.choice((1, 3, 20)))]
    if control == "text":
        args["default_value"] = "start"
    return args


def _control_asked(args: dict[str, Any], obj: Obj) -> bool:
    """True when the new control *obj* has the type, label, items and value that *args* asked for."""
    control = obj["control"]
    return (
        obj["name"] == args["name"]
        and control["model"] == _MODELS[args["control"]]
        and control.get("label", args["label"]) == args["label"]
        and ("items" not in args or control["stringitemlist"] == tuple(args["items"]))
        and ("default_value" not in args or control["text"] == args["default_value"])
    )


def _form_allow(host: _Host, count: int) -> Allow:
    # Writer anchors each control as a character, so the caret's paragraph changes.
    return Allow(new=count, base=host.body(replaced=1, added=1))


def _make_form_one(host: _Host) -> ObjAction:
    def make(_view: ObjSnap, rng: random.Random) -> ObjCall:
        control = rng.choice(tuple(_MODELS))
        args = _control_args(rng, f"Ctl{rng.randrange(1000)}", control)
        return Call(
            args=host.args(**args),
            allowed=_form_allow(host, 1),
            landed=_added(host, 1, lambda new: _control_asked(args, new[0])),
        )

    return _action("form_create_one", "form_create_control", "forms", make)


def _make_form_many(host: _Host) -> ObjAction:
    def make(_view: ObjSnap, rng: random.Random) -> ObjCall:
        count = rng.choice((2, 3, 8))
        fields = [
            _control_args(rng, f"Multi{rng.randrange(1000)}_{i}", rng.choice(("checkbox", "text", "listbox")))
            for i in range(count)
        ]
        if host.app in _SLIDES:
            for item in fields:
                item["page"] = host.page

        def check(new: list[Obj]) -> bool:
            return all(any(_control_asked(args, obj) for obj in new) for args in fields)

        return Call(args={"fields": fields}, allowed=_form_allow(host, count), landed=_added(host, count, check))

    return _action("form_create_many", "form_create", "forms", make)


# The arguments, the object fields that may change, the control record keys named, and the check.
ControlSpec = tuple[dict[str, Any], tuple[str, ...], tuple[str, ...], Callable[[Obj, Obj], bool]]


def _control_edit(host: _Host, name: str, models: tuple[str, ...], spec: Callable[[random.Random, Obj], ControlSpec]) -> ObjAction:
    def make(view: ObjSnap, rng: random.Random) -> ObjCall | None:
        found = [(k, o) for k, o in host.find(view, "control") if not models or o["control"]["model"] in models]
        if not found:
            return None
        key, obj = found[-1]
        extra, fields, named, check = spec(rng, obj)
        allowed = {(key, f) for f in fields}
        renamed = "new_name" in extra

        def landed(_before: ObjSnap, after: ObjSnap) -> bool:
            got = host.objects(after).get(host.key(extra["new_name"]) if renamed else key)
            if got is None or not check(obj, got) or not _same_except(obj["control"], got["control"], *named):
                return False
            # A renamed control is a new key, so nothing else compares the rest of it.
            return not renamed or _same_except(obj, got, "name", "control")

        return Call(
            args=host.args(name=obj["name"], **extra),
            allowed=Allow(new=int(renamed), gone=frozenset({key}) if renamed else frozenset(), fields=frozenset(allowed)),
            landed=landed,
        )

    return _action(f"form_edit_{name}", "form_edit_control", "forms", make)


def _control_rename(rng: random.Random, _obj: Obj) -> ControlSpec:
    new_name = f"Renamed{rng.randrange(1000)}"
    return {"new_name": new_name}, (), ("group",), lambda _o, new: new["name"] == new_name


def _control_value(rng: random.Random, obj: Obj) -> ControlSpec:
    text = rng.choice(SAMPLE_TEXTS)
    if obj["control"]["model"] == "CheckBox":
        state = 0 if obj["control"]["state"] else 1
        return {"state": state}, ("control",), ("state",), lambda _o, new: new["control"]["state"] == state
    want = text.replace("\n", "")
    return (
        {"text": text},
        ("control", "text"),
        ("text",),
        lambda _o, new: new["control"]["text"].replace("\r", "").replace("\n", "") == want,
    )


def _control_items(rng: random.Random, _obj: Obj) -> ControlSpec:
    items = [f"Choice {i}" for i in range(rng.choice((1, 4, 30)))]
    # A new list drops the selection.
    named = ("stringitemlist", "selecteditems")
    return {"items": items}, ("control",), named, lambda _o, new: new["control"]["stringitemlist"] == tuple(items)


def _control_place(host: _Host) -> Callable[[random.Random, Obj], ControlSpec]:
    def spec(rng: random.Random, _obj: Obj) -> ControlSpec:
        x, y = rng.randrange(1000, 8000), rng.randrange(1000, 6000)
        args = {"x": x, "y": y, "width": rng.choice(_LENGTHS), "height": rng.choice((500, 1500))}
        return args, ("pos", "size"), (), lambda _o, new: _asked(host, args, new)

    return spec


def _make_form_delete(host: _Host) -> ObjAction:
    def make(view: ObjSnap, _rng: random.Random) -> ObjCall | None:
        found = host.last(view, "control")
        if found is None:
            return None
        key, obj = found
        return Call(
            args=host.args(name=obj["name"]),
            allowed=Allow(gone=frozenset({key}), base=host.body(replaced=1)),
            landed=lambda _b, after: key not in host.objects(after),
        )

    return _action("form_delete", "form_delete_control", "forms", make)


# --- Document: undo, redo, save, properties ---------------------------------


def _make_history(direction: int) -> ObjAction:
    tool = "document_undo" if direction < 0 else "document_redo"
    depth = "undo" if direction < 0 else "redo"

    def make(view: ObjSnap, rng: random.Random) -> ObjCall | None:
        available = view["_state"][depth]
        if not available:
            return None
        steps = min(rng.choice((1, 2, 3)), available)
        return Call(
            args={"steps": steps},
            allowed=Allow(),
            landed=lambda before, after: after["_state"][depth] == before["_state"][depth] - steps,
            history_steps=direction * steps,
        )

    return _action(tool, tool, "document", make)


def _make_save(host: _Host, how: str) -> ObjAction:
    suffixes = {"writer": ".docx", "calc": ".xlsx", "impress": ".pptx", "draw": ".otg"}

    def make(view: ObjSnap, rng: random.Random) -> ObjCall | None:
        args: dict[str, Any] = {}
        if how == "other_format":
            args["path"] = str(_tmp_dir() / f"save_{host.app}_{rng.randrange(10**6)}{suffixes[host.app]}")
        elif not view["_state"]["url"]:
            return None

        def landed(before: ObjSnap, after: ObjSnap) -> bool:
            state = after["_state"]
            return state["file"] is not None and state["file"] != before["_state"]["file"]

        # Saving writes the file and adds no undo step.
        return Call(args=args, allowed=Allow(), landed=landed, expect_undo=False)

    return _action(f"document_save_{how}", "document_save", "document", make)


def _make_properties(host: _Host, mode: str) -> ObjAction:
    def make(view: ObjSnap, rng: random.Random) -> ObjCall | None:
        text = rng.choice(SAMPLE_TEXTS)
        if mode == "builtin":
            args: dict[str, Any] = {
                "title": text,
                "subject": "Sub",
                "author": "Ada",
                "description": "Desc",
                "keywords": ["a", "b"][: rng.choice((0, 2))],
            }
            want = {**view["_meta"], **args, "keywords": tuple(args["keywords"])}
        elif mode == "custom_set":
            args = {"user_defined": {"Matter": text, "Client": "Acme"}}
            want = {**view["_meta"], "custom": {**view["_meta"]["custom"], **args["user_defined"]}}
        else:
            names = list(view["_meta"]["custom"])
            if not names:
                return None
            args = {"remove_user_defined": [names[-1]]}
            want = {**view["_meta"], "custom": {k: v for k, v in view["_meta"]["custom"].items() if k != names[-1]}}
        return Call(
            args=args,
            allowed=Allow(meta=True, base=host.body(parts=("document",))),
            landed=lambda _b, after: after["_meta"] == want,
            # LibreOffice records no undo step for document properties.
            expect_undo=False,
        )

    return _action(f"document_properties_{mode}", "document_set_properties", "document", make)


# --- Registry ---------------------------------------------------------------


def _actions_for(host: _Host) -> tuple[ObjAction, ...]:
    shapes: list[ObjAction] = [_make_create(host, kind) for kind in ("preset", "textbox", "line", "connector", "polygon")]
    for name, kinds, spec, follows in (
        ("place_size", ("preset", "textbox"), _spec_place_size(host), True),
        ("end_points", ("line",), _spec_end_points(host), False),
        ("text", ("preset", "textbox"), _spec_text, False),
        ("fill", ("preset", "textbox"), _spec_fill, False),
        ("gradient", ("preset",), _spec_gradient, False),
        ("outline", ("preset", "textbox", "line"), _spec_outline, False),
        ("arrowheads", ("line",), _spec_arrowheads, False),
        ("font", ("preset", "textbox"), _spec_font, False),
        ("text_alignment", ("preset", "textbox"), _spec_alignment, False),
        ("flip", ("preset",), _spec_flip, False),
        ("rotate", ("preset", "textbox", "polygon"), _spec_rotate(host, False), True),
        ("rotate_about_point", ("preset", "textbox"), _spec_rotate(host, True), True),
    ):
        shapes.append(_shape_edit(host, f"shape_edit_{name}", kinds, spec, follows=follows))
    shapes.append(_shape_edit(host, "shape_edit_corner_radius", ("preset",), _spec_corner, types=("rectangle", "round-rectangle")))
    shapes += [
        _make_stack(host, "back"),
        _make_stack(host, "front"),
        _make_rename(host),
        _make_group_child(host),
        *(_many(host, mode) for mode in ("create", "mixed", "fail")),
        _make_connect(host),
        *(_make_diagram(host, layout) for layout in ("horizontal_flow", "vertical_flow", "grid", "custom")),
        _make_group(host),
        _make_ungroup(host),
        *(
            _make_align(host, a)
            for a in ("left", "center_horizontal", "right", "top", "center_vertical", "bottom")
        ),
        *(_make_distribute(host, axis) for axis in ("horizontal", "vertical")),
        *(_make_delete(host, how) for how in ("on_page", "in_group", "list", "pattern")),
    ]
    charts = [
        _chart_create(host),
        _chart_edit(host, "data", _chart_data(host.app)),
        _chart_edit(host, "type", _chart_type),
        _chart_edit(host, "titles", _chart_titles),
        _chart_edit(host, "legend", _chart_legend),
        _chart_edit(host, "colors", _chart_colors),
        _chart_edit(host, "background", _chart_background),
        _chart_edit(host, "3d", _chart_flag("is_3d", "3d")),
        _chart_edit(host, "stacked", _chart_flag("stacked", "stacked")),
        _chart_edit(host, "percent", _chart_flag("percent", "percent")),
        _make_chart_delete(host),
    ]
    images = [
        *(_make_image_insert(host, w) for w in (("caret", "paragraph", "header", "footer") if host.writer else ("page",))),
        _image_edit(host, "replace_file", _image_replace(False), "image_replace"),
        _image_edit(host, "replace_file_and_size", _image_replace(True), "image_replace"),
        _image_edit(host, "size", _image_size),
        _image_edit(host, "alt_text", _image_alt),
        _image_edit(host, "crop_edges", _image_crop_prop),
        _image_edit(host, "crop", _image_crop_tool, "image_crop_and_highlight"),
        _image_edit(host, "highlight", _image_highlight, "image_crop_and_highlight"),
        _make_image_delete(host),
    ]
    if host.writer:
        images += [_image_edit(host, "anchor", _image_anchor), _image_edit(host, "alignment", _image_align)]
    special: list[ObjAction] = []
    if host.writer:
        special += [
            _make_frame_insert(host, where)
            for where in ("paragraph", "page", "character", "inline", "in_frame", "found_text", "beginning", "end", "selection")
        ]
        special += [
            _frame_edit(host, "size", _frame_size),
            _frame_edit(host, "anchor", _frame_anchor),
            _frame_edit(host, "alignment", _frame_align),
            _make_frame_delete(host),
            _make_embedded(host, "empty"),
            _make_embedded(host, "data"),
        ]
    if host.app in _SLIDES:
        special += [_make_math(host, "latex"), _make_math(host, "mathml")]
        special += [_make_fill_fields(host, "textboxes"), _make_fill_fields(host, "control")]
    forms = [
        _make_form_one(host),
        _make_form_many(host),
        _control_edit(host, "rename", (), _control_rename),
        _control_edit(host, "value", ("CheckBox", "Edit"), _control_value),
        _control_edit(host, "items", ("ListBox", "ComboBox"), _control_items),
        _control_edit(host, "place_size", (), _control_place(host)),
        _make_form_delete(host),
    ]
    document = [
        _make_history(-1),
        _make_history(1),
        _make_save(host, "other_format"),
        _make_save(host, "in_place"),
        _make_properties(host, "builtin"),
        _make_properties(host, "custom_set"),
        _make_properties(host, "custom_remove"),
    ]
    return (*shapes, *charts, *images, *special, *forms, *document)


OBJECT_ACTIONS: dict[str, tuple[ObjAction, ...]] = {name: _actions_for(host) for name, host in _HOSTS.items()}


# --- Documents and targets --------------------------------------------------


def _add_objects(ctx: Any, doc: Any, host: _Host) -> None:
    """Add one of each kind of object the edits work on to the host page, through the tools."""

    def run(tool: str, args: dict[str, Any]) -> dict[str, Any]:
        result = TestingFactory.execute_tool(doc, ctx, tool, args, doc_type=host.app)
        assert result.get("status") == "ok", f"{host.app} fixture {tool} failed: {result}"
        return result

    def shape(name: str, **args: Any) -> None:
        run("shape_upsert", host.args(action="create", name=name, **args))

    # A text box added while LibreOffice is still opening the document gets another height.
    ctx.getServiceManager().createInstanceWithContext("com.sun.star.awt.Toolkit", ctx).processEventsToIdle()

    shape("ObjRect", shape_type="rectangle", x=1000, y=1000, width=3000, height=1500, text="Alpha")
    shape("ObjOval", shape_type="ellipse", x=6000, y=1000, width=3000, height=1500, text="Beta")
    run("shape_connect", host.args(start="ObjRect", end="ObjOval"))
    shape("ObjG1", shape_type="rectangle", x=1000, y=4000, width=2000, height=1000, text="One")
    shape("ObjG2", shape_type="ellipse", x=4000, y=4000, width=2000, height=1000, text="Two")
    run("shape_group", host.args(indices=["ObjG1", "ObjG2"], name="ObjGroup"))
    shape("ObjLine", shape_type="line", x=1000, y=6000, width=3000, height=1000)
    shape("ObjPoly", shape_type="polygon", points=[[5000, 6000], [7000, 6000], [6000, 7500]])
    shape("ObjText", shape_type="text", x=8000, y=6000, width=4000, height=1000, text="Gamma")
    for control, name in (("checkbox", "ObjCheck"), ("text", "ObjField"), ("listbox", "ObjList")):
        args: dict[str, Any] = {"control": control, "name": name, "label": name}
        if control == "listbox":
            args["items"] = ["a", "b"]
        run("form_create_control", host.args(**args))
    run("image_insert", host.args(path=_png(24, 16), width_mm=20))
    if host.app != "calc":
        chart: dict[str, Any] = {"chart_type": "column", "headers": ["Q", "Sales"], "rows": [["Q1", 3], ["Q2", 5]]}
        run("chart_upsert", host.args(**chart))
    if host.app == "calc":
        sheet = doc.getSheets().getByIndex(0)
        doc.getCurrentController().setActiveSheet(sheet)
    run("document_set_properties", {"user_defined": {"Existing": "yes"}})


def _clear_properties(doc: Any) -> None:
    """Blank the document properties, which rebuilding the basic document leaves in place."""
    props = doc.getDocumentProperties()
    props.Title = props.Subject = props.Author = props.Description = ""
    props.Keywords = ()
    custom = props.getUserDefinedProperties()
    for prop in custom.getPropertyValues():
        custom.removeProperty(prop.Name)


def _object_opener(host: _Host, base: AppTarget[Any, Any]) -> Callable[[Any], AbstractContextManager[tuple[Any, Callable[[], None]]]]:
    """*base*'s basic document with :func:`_add_objects` on top, rebuilt on reset."""

    @contextmanager
    def open_doc(ctx: Any) -> Iterator[tuple[Any, Callable[[], None]]]:
        with base.open_doc(ctx) as (doc, reset):

            def build() -> None:
                _add_objects(ctx, doc, host)
                # The first save of a document changes it (object sizes, styles), so save before any edit.
                base.app.save_snapshots(ctx, doc)
                doc.getUndoManager().clear()

            def reset_objects() -> None:
                if host.writer:
                    # An edit can leave a shape selected. Wiping the page then strands the view with
                    # no text caret, which the control insert needs; Escape goes back to the text.
                    execute_dispatch(ctx, doc.getCurrentController(), ".uno:Escape")
                _clear_properties(doc)
                reset()
                build()

            build()
            yield doc, reset_objects

    return open_doc


def _known(groups: dict[tuple[CheckName, str], str]) -> dict[tuple[str, CheckName], str]:
    """One entry per action named in each ``(check, reason)`` group."""
    return {(name, check): reason for (check, reason), names in groups.items() for name in names.split()}


# Edits that fail a check today. The reasons are sorted elsewhere.
KNOWN_FAILURES: dict[str, dict[tuple[str, CheckName], str]] = {
    "writer": _known({
        ("landed", "a new connector gets no width or height"): (
            "shape_create_connector"
        ),
        ("landed", "gaps stay unequal when the last shape does not reach farthest"): (
            "shape_distribute_vertical"
        ),
        ("landed", "the edit does not leave the asked-for result"): (
            "shape_group"
        ),
        ("neighbours", "re-anchoring moves the picture to the top of the stacking order"): (
            "image_anchor image_alignment"
        ),
        ("refused", "a failing batch item is reported as TOOL_EXECUTION_ERROR"): (
            "shape_many_fail"
        ),
        ("save", "the saved file differs after reload"): (
            "shape_create_preset shape_create_textbox shape_create_line shape_create_connector "
            "shape_create_polygon shape_edit_text shape_edit_arrowheads shape_edit_flip shape_many_create "
            "shape_many_mixed shape_connect shape_diagram_horizontal_flow shape_diagram_vertical_flow "
            "shape_diagram_grid shape_diagram_custom shape_group shape_ungroup shape_delete_on_page "
            "shape_delete_list shape_delete_pattern chart_create chart_delete image_insert_caret "
            "image_insert_header image_delete frame_insert_page frame_insert_inline frame_insert_in_frame "
            "embedded_insert_empty embedded_insert_data form_create_one"
        ),
        ("undo", "the edit records no undo step"): (
            "shape_edit_place_size shape_edit_text shape_edit_fill shape_edit_gradient shape_edit_outline "
            "shape_edit_arrowheads shape_edit_font shape_edit_text_alignment shape_edit_flip "
            "shape_edit_corner_radius shape_stack_back shape_stack_front shape_edit_in_group shape_align_left "
            "shape_align_center_horizontal shape_align_right shape_align_center_vertical shape_align_bottom "
            "shape_distribute_vertical chart_data chart_type chart_titles chart_legend chart_colors "
            "chart_background chart_3d chart_stacked chart_percent image_crop_edges form_edit_place_size"
        ),
        ("undo", "the edit records two undo steps"): (
            "shape_group"
        ),
        ("undo", "undo does not restore the earlier state"): (
            "shape_edit_end_points shape_edit_rotate shape_edit_rotate_about_point shape_many_mixed "
            "shape_many_fail chart_delete image_delete image_anchor image_alignment"
        ),
    }),
    "calc": _known({
        ("landed", "a new connector gets no width or height"): (
            "shape_create_connector"
        ),
        ("landed", "gaps stay unequal when the last shape does not reach farthest"): (
            "shape_distribute_vertical"
        ),
        ("neighbours", "the edit changes more than its target"): (
            "form_create_many"
        ),
        ("refused", "a failing batch item is reported as TOOL_EXECUTION_ERROR"): (
            "shape_many_fail"
        ),
        ("save", "the saved file differs after reload"): (
            "shape_create_preset shape_create_textbox shape_create_connector shape_create_polygon shape_edit_flip "
            "shape_stack_back shape_rename shape_many_create shape_many_mixed shape_connect "
            "shape_diagram_horizontal_flow shape_diagram_vertical_flow shape_diagram_grid shape_diagram_custom "
            "shape_group shape_ungroup chart_create image_insert_page form_create_one form_create_many "
            "form_edit_rename form_edit_place_size form_delete"
        ),
        ("undo", "the edit records no undo step"): (
            "shape_edit_place_size shape_edit_end_points shape_edit_text shape_edit_fill shape_edit_gradient "
            "shape_edit_outline shape_edit_arrowheads shape_edit_font shape_edit_text_alignment shape_edit_flip "
            "shape_edit_rotate shape_edit_rotate_about_point shape_edit_corner_radius shape_stack_back "
            "shape_stack_front shape_edit_in_group shape_align_left shape_align_center_horizontal "
            "shape_align_right shape_align_center_vertical shape_align_bottom shape_distribute_vertical "
            "chart_type chart_titles chart_legend chart_colors chart_background chart_3d chart_stacked "
            "chart_percent image_replace_file image_replace_file_and_size image_size image_crop_edges image_crop "
            "image_highlight form_edit_place_size"
        ),
        ("undo", "the edit records two undo steps"): (
            "shape_group"
        ),
        ("undo", "undo does not restore the earlier state"): (
            "shape_many_fail"
        ),
        ("undo", "undo leaves the new objects in place"): (
            "shape_create_preset shape_create_textbox shape_create_line shape_create_connector "
            "shape_create_polygon shape_many_create shape_many_mixed shape_connect shape_diagram_horizontal_flow "
            "shape_diagram_vertical_flow shape_diagram_grid shape_diagram_custom chart_delete image_insert_page "
            "form_create_many"
        ),
    }),
    "impress": _known({
        ("landed", "a new connector gets no width or height"): (
            "shape_create_connector"
        ),
        ("landed", "gaps stay unequal when the last shape does not reach farthest"): (
            "shape_distribute_vertical"
        ),
        ("refused", "a failing batch item is reported as TOOL_EXECUTION_ERROR"): (
            "shape_many_fail"
        ),
        ("save", "the saved file differs after reload"): (
            "shape_create_preset shape_create_textbox shape_create_line shape_create_connector "
            "shape_create_polygon shape_edit_end_points shape_edit_text shape_edit_fill shape_edit_outline "
            "shape_edit_font shape_edit_flip shape_stack_back shape_stack_front shape_many_create "
            "shape_many_mixed shape_many_fail shape_connect shape_diagram_horizontal_flow "
            "shape_diagram_vertical_flow shape_diagram_grid shape_diagram_custom shape_group shape_ungroup "
            "chart_titles image_alt_text math_insert_latex math_insert_mathml"
        ),
        ("undo", "the edit records no undo step"): (
            "shape_align_left shape_align_center_horizontal shape_align_right shape_align_center_vertical "
            "shape_align_bottom shape_distribute_vertical chart_data chart_type chart_titles chart_legend "
            "chart_colors chart_background chart_3d chart_stacked chart_percent image_insert_page "
            "image_replace_file image_replace_file_and_size image_size image_crop_edges image_crop "
            "image_highlight shape_fill_textboxes shape_fill_control form_edit_value form_edit_items "
            "form_edit_place_size"
        ),
        ("undo", "the edit records two undo steps"): (
            "shape_group"
        ),
        ("undo", "undo does not restore the earlier state"): (
            "form_edit_rename"
        ),
        ("undo", "undo leaves the new objects in place"): (
            "shape_many_create shape_many_mixed shape_connect shape_diagram_horizontal_flow "
            "shape_diagram_vertical_flow shape_diagram_grid shape_diagram_custom chart_create math_insert_latex "
            "math_insert_mathml form_create_one form_create_many"
        ),
    }),
    "draw": _known({
        ("landed", "a new connector gets no width or height"): (
            "shape_create_connector"
        ),
        ("landed", "gaps stay unequal when the last shape does not reach farthest"): (
            "shape_distribute_vertical"
        ),
        ("refused", "a failing batch item is reported as TOOL_EXECUTION_ERROR"): (
            "shape_many_fail"
        ),
        ("save", "the saved file differs after reload"): (
            "shape_create_connector shape_edit_fill shape_edit_outline shape_many_mixed shape_many_fail"
        ),
        ("undo", "the edit records no undo step"): (
            "shape_align_left shape_align_center_horizontal shape_align_right shape_align_center_vertical "
            "shape_align_bottom shape_distribute_vertical chart_data chart_type chart_titles chart_legend "
            "chart_colors chart_background chart_3d chart_stacked chart_percent image_insert_page "
            "image_replace_file image_replace_file_and_size image_size image_crop_edges image_crop "
            "image_highlight shape_fill_textboxes shape_fill_control form_edit_value form_edit_items "
            "form_edit_place_size"
        ),
        ("undo", "the edit records two undo steps"): (
            "shape_group"
        ),
        ("undo", "undo does not restore the earlier state"): (
            "form_edit_rename"
        ),
        ("undo", "undo leaves the new objects in place"): (
            "shape_many_create shape_many_mixed shape_connect shape_diagram_horizontal_flow "
            "shape_diagram_vertical_flow shape_diagram_grid shape_diagram_custom chart_create math_insert_latex "
            "math_insert_mathml form_create_one form_create_many"
        ),
    }),
}

OBJECT_TARGETS: dict[str, AppTarget[ObjSnap, Allow]] = {}
for _app_name, _base in (("writer", writer.WRITER_TARGET), ("calc", CALC_TARGET), ("impress", IMPRESS_TARGET), ("draw", DRAW_TARGET)):
    OBJECT_TARGETS[_app_name] = AppTarget(
        name=f"{_app_name}-objects",
        app=object_app(_base.app),
        actions=OBJECT_ACTIONS[_app_name],
        known_failures=KNOWN_FAILURES[_app_name],
        open_doc=_object_opener(_HOSTS[_app_name], _base),
    )
