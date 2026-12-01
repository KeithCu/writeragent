"""Generate a low-poly sunset illustration in WriterAgent using polygon triangles."""

import json
import math
import random
import time

import writeragent as wa

# True: create all shapes in one fast upsert_many call.
# False: create shapes one by one so the illustration draws live.
BATCH_CREATE = False

GROUP_NAME = "LowPolySunset"
MIN_TRIANGLE_AREA = 2000
HORIZON_Y = 10500

Point = tuple[float, float]


def triangle_area(a: Point, b: Point, c: Point) -> float:
    """Return the area of triangle (a, b, c)."""
    return abs((b[0] - a[0]) * (c[1] - a[1]) - (c[0] - a[0]) * (b[1] - a[1])) / 2


def generate_jittered_grid(
    x0: float,
    x1: float,
    y0: float,
    y1: float,
    cols: int,
    rows: int,
    rng: random.Random,
    jitter: float = 300.0,
) -> list[tuple[Point, Point, Point]]:
    """Triangulate a rectangular region into a jittered grid of triangles."""
    vertices: dict[tuple[int, int], Point] = {}
    for r in range(rows + 1):
        for c in range(cols + 1):
            x = x0 + (x1 - x0) * c / cols
            y = y0 + (y1 - y0) * r / rows
            jx = rng.uniform(-jitter, jitter) if 0 < c < cols else 0.0
            jy = rng.uniform(-jitter, jitter) if 0 < r < rows else 0.0
            vertices[(r, c)] = (x + jx, y + jy)

    triangles: list[tuple[Point, Point, Point]] = []
    for r in range(rows):
        for c in range(cols):
            tl, tr = vertices[(r, c)], vertices[(r, c + 1)]
            br, bl = vertices[(r + 1, c + 1)], vertices[(r + 1, c)]
            if (r + c) % 2 == 0:
                triangles.extend([(tl, tr, br), (tl, br, bl)])
            else:
                triangles.extend([(tl, tr, bl), (tr, br, bl)])
    return triangles


class SunsetScene:
    """Builds and tracks low-poly triangle shapes in WriterAgent."""

    def __init__(self) -> None:
        self.refs: list[int] = []
        self.errors: list[tuple[str, str, str]] = []
        self.triangles_per_layer: dict[str, int] = {}
        self.pending: list[dict[str, object]] = []

    def add_triangle(self, name: str, a: Point, b: Point, c: Point, color: str) -> None:
        """Queue or immediately create one closed triangle polygon."""
        if triangle_area(a, b, c) < MIN_TRIANGLE_AREA:
            return

        layer = name.split("_")[0]
        self.triangles_per_layer[layer] = self.triangles_per_layer.get(layer, 0) + 1

        shape_args: dict[str, object] = {
            "shape_type": "polygon",
            "points": [[round(p[0]), round(p[1])] for p in (a, b, c)],
            "origin": "page",
            "fill_color": color,
            "fill_style": "solid",
            "line_color": color,
            "line_width": 20,
        }
        if BATCH_CREATE:
            self.pending.append({"action": "create", **shape_args})
        else:
            try:
                # No name: a named create checks every shape on the page for a duplicate.
                created = wa.shape.upsert("create", **shape_args)
                self.refs.append(int(created["index"]))
            except Exception as exc:
                self.errors.append((name, getattr(exc, "code", ""), str(exc)[:200]))

    def create_pieces(self) -> None:
        """Create every queued polygon triangle in one upsert_many call."""
        if not self.pending:
            return
        try:
            batch = wa.shape.upsert_many(self.pending)
        except Exception as exc:
            # On failure upsert_many removes shapes this call created.
            self.errors.append(("upsert_many", getattr(exc, "code", ""), str(exc)[:300]))
            return
        self.refs = [int(shape["index"]) for shape in batch["shapes"]]

    def add_mountain_range(self, prefix: str, ridge: list[Point], shades: list[str]) -> None:
        """Fill the area between a mountain ridge polyline and the horizon."""
        count = 0
        for i in range(len(ridge) - 1):
            p, q = ridge[i], ridge[i + 1]
            p_base, q_base = (p[0], HORIZON_Y), (q[0], HORIZON_Y)
            for a, b, c in [(p, q, p_base), (q, q_base, p_base)]:
                if triangle_area(a, b, c) >= MIN_TRIANGLE_AREA:
                    count += 1
                    self.add_triangle(f"{prefix}_{count:02d}", a, b, c, shades[count % len(shades)])


def clear_previous_group() -> None:
    """Remove a previous LowPolySunset group from the active page, leaving other shapes intact."""
    if wa.shape.count(match=GROUP_NAME)["count"]:
        wa.shape.delete_many(match=GROUP_NAME)


def build_sky(scene: SunsetScene, grid_rng: random.Random) -> None:
    """Draw the faceted sunset sky backdrop."""
    palette = wa.color.ramp(("#2B1055", "#5B1A78", "#B8336A", "#F26B38", "#FFC857"), 101)
    color_rng = random.Random(77)

    for idx, (a, b, c) in enumerate(generate_jittered_grid(2000, 19000, 3000, HORIZON_Y, 8, 5, grid_rng), start=1):
        centroid_y = (a[1] + b[1] + c[1]) / 3
        step = max(0, min(100, round((centroid_y - 3000) / 7500 * 100)))
        color = wa.color.shade(palette[step], color_rng.uniform(-0.06, 0.06))
        scene.add_triangle(f"sky_{idx:03d}", a, b, c, color)


def build_sun(scene: SunsetScene, cx: float, cy: float, radius: float) -> None:
    """Draw the faceted half-sun above the horizon."""
    segments = 10
    for k in range(segments):
        a0 = math.pi * k / segments
        a1 = math.pi * (k + 1) / segments
        if k in (0, segments - 1):
            color = "#FF9F1C"
        elif k % 2 == 0:
            color = "#FFD23F"
        else:
            color = "#FFB627"

        p1 = (cx + radius * math.cos(a0), cy - radius * math.sin(a0))
        p2 = (cx + radius * math.cos(a1), cy - radius * math.sin(a1))
        scene.add_triangle(f"sun_{k + 1:02d}", (cx, cy), p1, p2, color)


def build_mountains(scene: SunsetScene) -> None:
    """Draw the distant and foreground mountain ranges."""
    back_ridge: list[Point] = [
        (2000, 9300), (3300, 8100), (4600, 9000), (5900, 7800), (7300, 8900),
        (8300, 9900), (8900, 10500), (12100, 10500), (12700, 9800), (13900, 8500),
        (15200, 9200), (16600, 7900), (17800, 8800), (19000, 8300),
    ]
    front_ridge: list[Point] = [
        (2000, 9900), (3000, 9200), (4200, 9800), (5300, 8800), (6500, 9600),
        (7400, 10200), (8000, 10500), (13000, 10500), (13700, 10100), (14700, 9000),
        (15800, 9700), (17000, 9300), (18000, 9800), (19000, 9400),
    ]
    scene.add_mountain_range("mtnB", back_ridge, ["#4A2C6D", "#5A3A7E"])
    scene.add_mountain_range("mtnF", front_ridge, ["#2E1A47", "#24163A", "#1B2A4A"])


def build_water(scene: SunsetScene, grid_rng: random.Random, sun_cx: float) -> None:
    """Draw the water surface and sun reflection streaks."""
    water_a = ("#E2704A", "#3A2160")
    water_b = ("#F2A541", "#24163A")

    for idx, (a, b, c) in enumerate(generate_jittered_grid(2000, 19000, HORIZON_Y, 14500, 8, 3, grid_rng), start=1):
        t = ((a[1] + b[1] + c[1]) / 3 - HORIZON_Y) / 4000
        start_color, end_color = water_a if (idx - 1) % 2 == 0 else water_b
        scene.add_triangle(f"water_{idx:02d}", a, b, c, wa.color.lerp(start_color, end_color, t))

    reflections = [
        (10650, 1900, 150),
        (11100, 1500, -200),
        (11650, 1150, 120),
        (12300, 800, -120),
        (13050, 500, 80),
        (13800, 280, 0),
    ]
    for idx, (y, half_width, dx) in enumerate(reflections, start=1):
        scene.add_triangle(
            f"water_r{idx:02d}",
            (sun_cx - half_width, y),
            (sun_cx + half_width, y),
            (sun_cx + dx, y + 160),
            "#FFD23F",
        )


def group_shapes(refs: list[int], group_name: str) -> tuple[dict[str, object] | None, str | None]:
    """Group all created shapes into one group with the given Name."""
    try:
        return dict(wa.shape.group(indices=refs, name=group_name)), None
    except Exception as exc:
        return None, str(exc)[:300]


def main() -> dict[str, object]:
    """Create the low-poly sunset scene and return a summary of created shapes and timings."""
    t_start = time.time()
    clear_previous_group()

    t_create_start = time.time()
    scene = SunsetScene()
    grouped = False
    try:
        grid_rng = random.Random(7)
        sun_cx, sun_cy, sun_radius = 10500, HORIZON_Y, 2200

        build_sky(scene, grid_rng)
        build_sun(scene, sun_cx, sun_cy, sun_radius)
        build_mountains(scene)
        build_water(scene, grid_rng, sun_cx)
        scene.create_pieces()
        t_create = time.time() - t_create_start

        if scene.refs and not scene.errors:
            group_result, group_error = group_shapes(scene.refs, GROUP_NAME)
            grouped = group_error is None
        else:
            group_result, group_error = None, None
    finally:
        # Remove any ungrouped pieces left behind if creation or grouping failed.
        if scene.refs and not grouped:
            try:
                wa.shape.delete_many(indices=scene.refs)
            except Exception as cleanup_exc:
                print(f"Cleanup failed: {cleanup_exc}")

    summary = wa.shape.get_summary()
    top_level = [{k: v for k, v in dict(shape).items() if k != "children"} for shape in summary["shapes"]]

    return {
        "batch": BATCH_CREATE,
        "pieces_created": len(scene.refs),
        "triangles_per_layer": scene.triangles_per_layer,
        "errors": scene.errors,
        "group_result": group_result,
        "group_err": group_error,
        "top_level": top_level[:5],
        "top_count": len(top_level),
        "create_s": round(t_create, 2),
        "per_shape_s": round(t_create / max(1, len(scene.refs)), 4),
        "total_s": round(time.time() - t_start, 2),
    }


# Guard lets tests load this file without drawing; Run Python Script executes it as __main__.
if __name__ == "__main__":
    print(json.dumps(main(), indent=2))
