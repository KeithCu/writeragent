"""Generate an adjustable-resolution sunset illustration in WriterAgent using NumPy arrays.

Coordinates are in 1/100 mm from the top-left corner of the page (x increases
rightward, y increases downward). Each layer stores its triangles in one 3D
NumPy array of shape (N, 3, 2) -- N triangles, 3 corners, (x, y) coordinates --
so math on every triangle runs in a single array operation without a loop.
"""

import json
import time

# Numpy is auto-imported into Python scripts and =PY() cells.
# It is here to satisfy the extension's type-checking.
import numpy as np

import writeragent as wa

# True: create all shapes in one fast upsert_many call.
# False: create shapes one by one so the illustration draws live.
BATCH_CREATE = False

# Resolution controls triangle density on a linear scale (minimum 1):
#   1  = ultra-low poly (~116 triangles)
#   2  = low poly (default, 188 triangles)
#   5  = medium detail (~713 triangles)
#   10 = high poly (~1,954 triangles; set BATCH_CREATE = True for fast rendering)
RESOLUTION = 2

GROUP_NAME = "LowPolySunset"
MIN_TRIANGLE_AREA = 2000

SCENE_LEFT = 2000
SCENE_RIGHT = 19000
SKY_TOP = 3000
HORIZON_Y = 10500
WATER_BOTTOM = 14500
SUN_CENTER_X = 10500
SUN_RADIUS = 2200


class SceneDetail:
    """Per-layer resolution settings derived from the linear RESOLUTION scale."""

    def __init__(self, resolution: float) -> None:
        if resolution < 1:
            raise ValueError("RESOLUTION must be at least 1")
        # t = 0.0 at RESOLUTION = 2 (low-poly) and t = 1.0 at RESOLUTION = 10 (high-poly).
        t = (resolution - 2) / 8
        self.sky_cols: int = max(2, round(8 + 20 * t))
        self.sky_rows: int = max(2, round(5 + 13 * t))
        self.water_cols: int = self.sky_cols
        self.water_rows: int = max(1, round(3 + 7 * t))
        self.sun_segments: int = max(4, round(10 + 30 * t))
        self.mountain_subdivisions: int = max(1, round(1 + 7 * t))
        # Scale jitter inversely with grid density so facets stay ~20-26% of cell height
        # without folding triangles even when RESOLUTION > 10.
        self.grid_jitter: float = 300.0 / (1.0 + 2.0 * t)


def triangle_areas(tris: np.ndarray) -> np.ndarray:
    """Return the area of every triangle in an (N, 3, 2) array."""
    # Multi-axis slicing: ":" keeps all N triangles; 0, 1, 2 picks one corner.
    a = tris[:, 0]  # shape (N, 2)
    b = tris[:, 1]
    c = tris[:, 2]
    ab = b - a      # edge vectors A -> B for all N triangles at once
    ac = c - a      # edge vectors A -> C
    return np.abs(ab[:, 0] * ac[:, 1] - ab[:, 1] * ac[:, 0]) / 2


def triangle_centroid_y(tris: np.ndarray) -> np.ndarray:
    """Return the y coordinate of every triangle's centroid."""
    # Pick all triangles (:), all 3 corners (:), and only the y value (1) -> shape (N, 3).
    corner_ys = tris[:, :, 1]
    # Average across the 3 corners (axis=1) to get one y value per triangle -> shape (N,).
    return corner_ys.mean(axis=1)


def generate_jittered_grid(
    x0: float,
    x1: float,
    y0: float,
    y1: float,
    cols: int,
    rows: int,
    rng: np.random.Generator,
    jitter: float = 300.0,
) -> np.ndarray:
    """Triangulate a rectangular region into a jittered grid of (N, 3, 2) triangles."""
    # Build evenly spaced ticks along x and y, then pair them into 2D coordinate tables
    # of shape (rows + 1, cols + 1).
    xs = np.linspace(x0, x1, cols + 1)
    ys = np.linspace(y0, y1, rows + 1)
    grid_x, grid_y = np.meshgrid(xs, ys)

    # Jitter only interior points so the outer rectangle stays straight.
    # Like Python list slicing, 1:-1 skips the first and last row or column.
    grid_y[1:-1, :] += rng.uniform(-jitter, jitter, size=grid_y[1:-1, :].shape)
    grid_x[:, 1:-1] += rng.uniform(-jitter, jitter, size=grid_x[:, 1:-1].shape)

    # Stack the x and y tables into a (rows + 1, cols + 1, 2) grid of (x, y) points.
    points = np.stack([grid_x, grid_y], axis=-1)

    # Plain Python loops are clearest for splitting each grid cell into two triangles
    # in row-by-row drawing order, alternating the diagonal in a checkerboard pattern.
    triangles = []
    for r in range(rows):
        for c in range(cols):
            tl = points[r, c]
            tr = points[r, c + 1]
            bl = points[r + 1, c]
            br = points[r + 1, c + 1]
            if (r + c) % 2 == 0:
                triangles.extend([(tl, tr, br), (tl, br, bl)])
            else:
                triangles.extend([(tl, tr, bl), (tr, br, bl)])
    return np.array(triangles, dtype=float)


class SunsetScene:
    """Builds and tracks low-poly triangle shapes in WriterAgent."""

    def __init__(self) -> None:
        self.refs: list[int] = []
        self.errors: list[tuple[str, str, str]] = []
        self.triangles_per_layer: dict[str, int] = {}
        self.pending: list[dict[str, object]] = []

    def add_layer(self, layer: str, tris: np.ndarray, colors: list[str]) -> None:
        """Queue or immediately create one polygon per triangle, skipping tiny slivers."""
        areas = triangle_areas(tris).tolist()
        points = np.round(tris).astype(int).tolist()
        count = 0
        for corners, color, area in zip(points, colors, areas):
            if area < MIN_TRIANGLE_AREA:
                continue
            count += 1
            shape_args: dict[str, object] = {
                "shape_type": "polygon",
                "points": corners,
                "origin": "page",
                "fill_color": color,
                "fill_style": "solid",
                "line_color": color,
                "line_width": 20,
            }
            if BATCH_CREATE:
                self.pending.append({"action": "create", **shape_args})
                continue
            try:
                # No name: a named create checks every shape on the page for a duplicate.
                created = wa.shape.upsert("create", **shape_args)
                self.refs.append(int(created["index"]))
            except Exception as exc:
                self.errors.append((f"{layer}_{count:03d}", getattr(exc, "code", ""), str(exc)[:200]))
        self.triangles_per_layer[layer] = self.triangles_per_layer.get(layer, 0) + count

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

    def add_mountain_range(
        self,
        layer: str,
        ridge: list[tuple[float, float]],
        shades: list[str],
        subdivisions: int = 1,
        rng: np.random.Generator | None = None,
    ) -> None:
        """Fill the area between a mountain ridge polyline and the horizon."""
        if subdivisions > 1:
            # Densify the ridge linearly, add small vertical jitter to interior points,
            # and clamp to the horizon so peaks stay above the water line.
            ridge_points = np.array(ridge, dtype=float)
            ridge_x = ridge_points[:, 0]
            ridge_y = ridge_points[:, 1]
            xs = np.linspace(ridge_x[0], ridge_x[-1], (len(ridge) - 1) * subdivisions + 1)
            ys = np.interp(xs, ridge_x, ridge_y)
            if rng is not None:
                ys[1:-1] += rng.uniform(-120, 120, size=len(xs) - 2)
            top = np.column_stack([xs, np.minimum(ys, HORIZON_Y)])
        else:
            top = np.array(ridge, dtype=float)
        # Copy the ridge points and flatten every y coordinate (column 1) down to the horizon.
        base = top.copy()
        base[:, 1] = HORIZON_Y

        # Shifted slicing pairs consecutive points into segments without a loop.
        left_top, right_top = top[:-1], top[1:]
        left_base, right_base = base[:-1], base[1:]

        # Split each trapezoid between a ridge segment and the horizon into two triangles.
        upper = np.stack([left_top, right_top, left_base], axis=1)
        lower = np.stack([right_top, right_base, left_base], axis=1)

        # Interleave upper and lower triangles using step-slicing (0::2 and 1::2).
        tris = np.empty((2 * len(upper), 3, 2))
        tris[0::2] = upper
        tris[1::2] = lower

        colors = [shades[i % len(shades)] for i in range(len(tris))]
        self.add_layer(layer, tris, colors)


def clear_previous_group() -> None:
    """Remove a previous LowPolySunset group from the active page, leaving other shapes intact."""
    if wa.shape.count(match=GROUP_NAME)["count"]:
        wa.shape.delete_many(match=GROUP_NAME)


def build_sky(scene: SunsetScene, grid_rng: np.random.Generator, detail: SceneDetail) -> None:
    """Draw the faceted sunset sky backdrop."""
    palette = wa.color.ramp(("#2B1055", "#5B1A78", "#B8336A", "#F26B38", "#FFC857"), 101)
    tris = generate_jittered_grid(
        SCENE_LEFT,
        SCENE_RIGHT,
        SKY_TOP,
        HORIZON_Y,
        detail.sky_cols,
        detail.sky_rows,
        grid_rng,
        jitter=detail.grid_jitter,
    )

    # Map each triangle's vertical position (0.0 at top to 1.0 at horizon) to a palette index.
    progress = (triangle_centroid_y(tris) - SKY_TOP) / (HORIZON_Y - SKY_TOP)
    palette_indices = np.clip(np.round(progress * 100), 0, 100).astype(int)
    tints = np.random.default_rng(77).uniform(-0.06, 0.06, size=len(tris))
    colors = [
        wa.color.shade(palette[idx], tint)
        for idx, tint in zip(palette_indices.tolist(), tints.tolist())
    ]
    scene.add_layer("sky", tris, colors)


def build_sun(scene: SunsetScene, cx: float, cy: float, radius: float, segments: int) -> None:
    """Draw the faceted half-sun above the horizon."""
    angles = np.linspace(0, np.pi, segments + 1)

    # Subtract sin(angles) so the arc curves upward (page y grows downward).
    rim_x = cx + radius * np.cos(angles)
    rim_y = cy - radius * np.sin(angles)
    # column_stack pairs two 1D arrays into a 2D array of (x, y) rows.
    rim = np.column_stack([rim_x, rim_y])

    center = np.full((segments, 2), [cx, cy], dtype=float)
    tris = np.stack([center, rim[:-1], rim[1:]], axis=1)

    # Outer wedges are deep orange; the rest alternate between two yellows.
    colors = []
    for k in range(segments):
        if k in (0, segments - 1):
            colors.append("#FF9F1C")
        elif k % 2 == 0:
            colors.append("#FFD23F")
        else:
            colors.append("#FFB627")
    scene.add_layer("sun", tris, colors)


def build_mountains(scene: SunsetScene, rng: np.random.Generator, detail: SceneDetail) -> None:
    """Draw the distant and foreground mountain ranges."""
    back_ridge = [
        (2000, 9300), (3300, 8100), (4600, 9000), (5900, 7800), (7300, 8900),
        (8300, 9900), (8900, 10500), (12100, 10500), (12700, 9800), (13900, 8500),
        (15200, 9200), (16600, 7900), (17800, 8800), (19000, 8300),
    ]
    front_ridge = [
        (2000, 9900), (3000, 9200), (4200, 9800), (5300, 8800), (6500, 9600),
        (7400, 10200), (8000, 10500), (13000, 10500), (13700, 10100), (14700, 9000),
        (15800, 9700), (17000, 9300), (18000, 9800), (19000, 9400),
    ]
    scene.add_mountain_range(
        "mtnB",
        back_ridge,
        ["#4A2C6D", "#5A3A7E"],
        subdivisions=detail.mountain_subdivisions,
        rng=rng,
    )
    scene.add_mountain_range(
        "mtnF",
        front_ridge,
        ["#2E1A47", "#24163A", "#1B2A4A"],
        subdivisions=detail.mountain_subdivisions,
        rng=rng,
    )


def build_water(scene: SunsetScene, grid_rng: np.random.Generator, sun_cx: float, detail: SceneDetail) -> None:
    """Draw the water surface and sun reflection streaks."""
    water_a = ("#E2704A", "#3A2160")
    water_b = ("#F2A541", "#24163A")

    tris = generate_jittered_grid(
        SCENE_LEFT,
        SCENE_RIGHT,
        HORIZON_Y,
        WATER_BOTTOM,
        detail.water_cols,
        detail.water_rows,
        grid_rng,
        jitter=detail.grid_jitter,
    )
    depth = (triangle_centroid_y(tris) - HORIZON_Y) / (WATER_BOTTOM - HORIZON_Y)
    colors = [
        wa.color.lerp(*(water_a if i % 2 == 0 else water_b), t)
        for i, t in enumerate(depth.tolist())
    ]
    scene.add_layer("water", tris, colors)

    # Each streak is (y, half_width, dx): a downward-pointing triangle under the sun.
    streak_specs = [
        (10650, 1900, 150),
        (11100, 1500, -200),
        (11650, 1150, 120),
        (12300, 800, -120),
        (13050, 500, 80),
        (13800, 280, 0),
    ]
    streaks = np.array(
        [
            [(sun_cx - half_w, y), (sun_cx + half_w, y), (sun_cx + dx, y + 160)]
            for y, half_w, dx in streak_specs
        ],
        dtype=float,
    )
    scene.add_layer("water_r", streaks, ["#FFD23F"] * len(streaks))


def group_shapes(refs: list[int], group_name: str) -> tuple[dict[str, object] | None, str | None]:
    """Group all created shapes into one group with the given Name."""
    try:
        return dict(wa.shape.group(indices=refs, name=group_name)), None
    except Exception as exc:
        return None, str(exc)[:300]


def main(resolution: float = RESOLUTION) -> dict[str, object]:
    """Create the sunset scene at *resolution* and return a summary of shapes and timings."""
    detail = SceneDetail(resolution)
    t_start = time.time()
    clear_previous_group()

    t_create_start = time.time()
    scene = SunsetScene()
    grouped = False
    try:
        grid_rng = np.random.default_rng(7)

        build_sky(scene, grid_rng, detail)
        build_sun(scene, SUN_CENTER_X, HORIZON_Y, SUN_RADIUS, detail.sun_segments)
        build_mountains(scene, grid_rng, detail)
        build_water(scene, grid_rng, SUN_CENTER_X, detail)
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
        "resolution": resolution,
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
    summary = main()
    print(json.dumps(summary, indent=2))
    result = str(summary["pieces_created"]) + " triangles"
