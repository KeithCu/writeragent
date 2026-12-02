"""Generate a low-poly sunset illustration in WriterAgent using polygon triangles."""

import json
import time

import numpy as np

import writeragent as wa

# True: create all shapes in one fast upsert_many call.
# False: create shapes one by one so the illustration draws live.
BATCH_CREATE = False

GROUP_NAME = "LowPolySunset"
MIN_TRIANGLE_AREA = 2000
HORIZON_Y = 10500

# Triangles are float arrays of shape (N, 3, 2): N triangles, 3 corners, (x, y).


def triangle_areas(tris: np.ndarray) -> np.ndarray:
    """Return the area of every triangle in an (N, 3, 2) array."""
    ab = tris[:, 1] - tris[:, 0]
    ac = tris[:, 2] - tris[:, 0]
    return np.abs(ab[:, 0] * ac[:, 1] - ac[:, 0] * ab[:, 1]) / 2


def triangle_centroid_y(tris: np.ndarray) -> np.ndarray:
    """Return the y coordinate of every triangle's centroid."""
    return tris[:, :, 1].mean(axis=1)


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
    # Vertex grid of shape (rows + 1, cols + 1, 2); only interior vertices are jittered
    # so the outer edge of the region stays straight.
    verts = np.stack(np.meshgrid(np.linspace(x0, x1, cols + 1), np.linspace(y0, y1, rows + 1)), axis=-1)
    verts[1:-1, :, 1] += rng.uniform(-jitter, jitter, (rows - 1, cols + 1))
    verts[:, 1:-1, 0] += rng.uniform(-jitter, jitter, (rows + 1, cols - 1))

    tl, tr, bl, br = verts[:-1, :-1], verts[:-1, 1:], verts[1:, :-1], verts[1:, 1:]
    # Alternate the split diagonal in a checkerboard so the facets do not all lean one way.
    even = ((np.arange(rows)[:, None] + np.arange(cols)) % 2 == 0)[..., None, None]
    first = np.where(even, np.stack([tl, tr, br], axis=2), np.stack([tl, tr, bl], axis=2))
    second = np.where(even, np.stack([tl, br, bl], axis=2), np.stack([tr, br, bl], axis=2))
    return np.stack([first, second], axis=2).reshape(-1, 3, 2)


class SunsetScene:
    """Builds and tracks low-poly triangle shapes in WriterAgent."""

    def __init__(self) -> None:
        self.refs: list[int] = []
        self.errors: list[tuple[str, str, str]] = []
        self.triangles_per_layer: dict[str, int] = {}
        self.pending: list[dict[str, object]] = []

    def add_layer(self, layer: str, tris: np.ndarray, colors: list[str]) -> None:
        """Queue or immediately create one polygon per triangle, skipping tiny slivers."""
        keep = (triangle_areas(tris) >= MIN_TRIANGLE_AREA).tolist()
        points = np.rint(tris).astype(int).tolist()
        count = 0
        for i, (corners, color) in enumerate(zip(points, colors)):
            if not keep[i]:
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

    def add_mountain_range(self, layer: str, ridge: list[tuple[float, float]], shades: list[str]) -> None:
        """Fill the area between a mountain ridge polyline and the horizon."""
        top = np.array(ridge, dtype=float)
        base = top.copy()
        base[:, 1] = HORIZON_Y
        # Two triangles per ridge segment: (p, q, p_base) and (q, q_base, p_base).
        first = np.stack([top[:-1], top[1:], base[:-1]], axis=1)
        second = np.stack([top[1:], base[1:], base[:-1]], axis=1)
        tris = np.stack([first, second], axis=1).reshape(-1, 3, 2)
        self.add_layer(layer, tris, [shades[i % len(shades)] for i in range(len(tris))])


def clear_previous_group() -> None:
    """Remove a previous LowPolySunset group from the active page, leaving other shapes intact."""
    if wa.shape.count(match=GROUP_NAME)["count"]:
        wa.shape.delete_many(match=GROUP_NAME)


def build_sky(scene: SunsetScene, grid_rng: np.random.Generator) -> None:
    """Draw the faceted sunset sky backdrop."""
    palette = wa.color.ramp(("#2B1055", "#5B1A78", "#B8336A", "#F26B38", "#FFC857"), 101)
    tris = generate_jittered_grid(2000, 19000, 3000, HORIZON_Y, 8, 5, grid_rng)
    steps = np.clip(np.rint((triangle_centroid_y(tris) - 3000) / 7500 * 100), 0, 100).astype(int)
    tints = np.random.default_rng(77).uniform(-0.06, 0.06, len(tris))
    scene.add_layer("sky", tris, [wa.color.shade(palette[s], t) for s, t in zip(steps.tolist(), tints.tolist())])


def build_sun(scene: SunsetScene, cx: float, cy: float, radius: float) -> None:
    """Draw the faceted half-sun above the horizon."""
    segments = 10
    angles = np.linspace(0, np.pi, segments + 1)
    rim = np.stack([cx + radius * np.cos(angles), cy - radius * np.sin(angles)], axis=-1)
    center = np.broadcast_to([cx, cy], (segments, 2))
    tris = np.stack([center, rim[:-1], rim[1:]], axis=1)
    # Outer wedges are deep orange; the rest alternate between two yellows.
    colors = ["#FF9F1C" if k in (0, segments - 1) else "#FFD23F" if k % 2 == 0 else "#FFB627" for k in range(segments)]
    scene.add_layer("sun", tris, colors)


def build_mountains(scene: SunsetScene) -> None:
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
    scene.add_mountain_range("mtnB", back_ridge, ["#4A2C6D", "#5A3A7E"])
    scene.add_mountain_range("mtnF", front_ridge, ["#2E1A47", "#24163A", "#1B2A4A"])


def build_water(scene: SunsetScene, grid_rng: np.random.Generator, sun_cx: float) -> None:
    """Draw the water surface and sun reflection streaks."""
    water_a = ("#E2704A", "#3A2160")
    water_b = ("#F2A541", "#24163A")

    tris = generate_jittered_grid(2000, 19000, HORIZON_Y, 14500, 8, 3, grid_rng)
    depth = (triangle_centroid_y(tris) - HORIZON_Y) / 4000
    colors = [wa.color.lerp(*(water_a if i % 2 == 0 else water_b), t) for i, t in enumerate(depth.tolist())]
    scene.add_layer("water", tris, colors)

    # Each streak is (y, half_width, dx): a downward-pointing triangle under the sun.
    y, half_width, dx = np.array([
        (10650, 1900, 150),
        (11100, 1500, -200),
        (11650, 1150, 120),
        (12300, 800, -120),
        (13050, 500, 80),
        (13800, 280, 0),
    ], dtype=float).T
    streaks = np.stack([
        np.stack([sun_cx - half_width, y], axis=-1),
        np.stack([sun_cx + half_width, y], axis=-1),
        np.stack([sun_cx + dx, y + 160], axis=-1),
    ], axis=1)
    scene.add_layer("water_r", streaks, ["#FFD23F"] * len(streaks))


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
        grid_rng = np.random.default_rng(7)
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
