#!/usr/bin/env python3
"""Write cost–correctness Pareto SVGs from a run_eval_multi summary JSON."""
from __future__ import annotations

import argparse
import datetime
import json

import matplotlib.patheffects as pe
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from run_eval_multi import (  # noqa: E402
    PARETO_DOMINATED,
    PARETO_FRONTIER,
    annotate_pareto_status,
    pareto_f1_distances,
)

# Snapshot exclusions: full 429s and MiniMax harness crash (re-run later).
DEFAULT_EXCLUDE = frozenset(
    {
        "nvidia/nemotron-3.5-lightning",
        "minimax/minimax-m3",
    }
)

# Okabe–Ito (color-blind friendly) for successive fronts.
OKABE_ITO = (
    "#E69F00",
    "#56B4E9",
    "#009E73",
    "#F0E442",
    "#0072B2",
    "#D55E00",
    "#CC79A7",
    "#000000",
)

LABEL_OFFSETS = (
    (7, 7),
    (7, -10),
    (-7, 8),
    (-7, -11),
    (10, 0),
    (-12, 2),
    (8, 12),
    (8, -14),
)

FOOTNOTE = (
    "Source: OpenRouter eval-1 board (infra-error and tool-round-limit rows retried with max_tool_rounds=50; "
    "org_chart_gen hand-scored visual overrides). "
    "All plotted models have python_shapes_flag + org_chart_gen (n_examples=19). "
    "Each point is labeled with model name and average correctness."
)


def load_eligible_summaries(
    path: Path,
    *,
    exclude: frozenset[str] = DEFAULT_EXCLUDE,
) -> list[dict[str, Any]]:
    rows = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(rows, list):
        raise ValueError(f"{path} is not a JSON array of model summaries")
    kept: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        model_id = str(row.get("openrouter_id") or "")
        if model_id in exclude:
            continue
        if "n_examples" not in row:
            row["n_examples"] = 17
        kept.append(row)
    annotate_pareto_status(kept)
    return kept


SHORT_NAMES: dict[str, str] = {
    "openai/gpt-oss-120b": "GPT-OSS 120B",
    "openai/gpt-oss-20b": "GPT-OSS 20B",
    "openai/gpt-5.6-luna": "Luna 5.6",
    "openai/gpt-6-luna": "Luna 6",
    "cohere/command-a-plus": "Command A+",
    "prism-ml/ternary-bonsai-2-27b": "Ternary Bonsai 2",
    "google/gemma-4-31b-it": "Gemma 4 31B",
    "google/gemma-4-26b-a4b-it": "Gemma 4 26B",
    "google/gemini-3.5-flash-lite": "Gemini 3.5 Lite",
    "meta/muse-spark-1.3-contributor": "Muse Spark 1.3",
    "meta/muse-spark-1.2-contributor": "Muse Spark 1.2",
    "meta/muse-glimmer-30b": "Muse Glimmer 30B 1.0",
    "deepseek/deepseek-v4-flash-0731": "DeepSeek F 0731",
    "deepseek/deepseek-v4.1-flash": "DeepSeek V4.1F",
    "z-ai/glm-5.3-flash": "GLM 5.3F",
    "z-ai/glm-5.3": "GLM 5.3",
    "x-ai/grok-4.6": "Grok 4.6",
    "inception/mercury-2.5-preview": "Mercury 2.5",
    "inception/mercury-3": "Mercury 3",
    "google/gemini-4-hydrogen": "Gemini 4 Hydrogen",
    "google/gemini-4-neon": "Gemini 4 Neon",
    "thinkingmachines/inkling-2-mini": "Inkling 2 Mini",
    "thinkingmachines/inkling-2-small": "Inkling 2 Small",
    "qwen/qwen4-35b-a3b": "Qwen4 35B",
    "amazon/ergo-1.0": "Ergo 1.0",
    "upstage/solar-mini-4-5": "Solar Mini 4.5",
    "meta/muse-glimmer-1.5": "Muse Glimmer 1.5",
    "meta/muse-ember-1.1": "Muse Ember 1.1",
    "google/gemini-helium": "Gemini Helium",
    "mistralai/mistral-5-nano": "Mistral 5 Nano",
    "mistralai/mistral-5-flash": "Mistral 5 Flash",
    "deepseek/deepseek-v4.1-flash-1214": "DeepSeek V4.1F 1214",
    "prime-intellect/intellect-4": "Intellect 4",
    "inception/mercury-2": "Mercury 2",
    "qwen/qwen3.8-27b": "Qwen 3.8 27B",
    "qwen/qwen3.8-flash": "Qwen 3.8F",
    "nvidia/nemotron-3.5-lightning": "Nemotron 3.5",
    "nvidia/nemotron-3-ultra-550b-a55b": "Nemotron Ultra",
    "nvidia/nemotron-3-super-120b-a12b": "Nemotron Super",
    "minimax/minimax-m3": "MiniMax M3",
    "poolside/laguna-s-2.1": "Laguna S 2.1",
    "poolside/laguna-xs-2.1": "Laguna XS 2.1",
    "ibm-granite/granite-4.2-8b": "Granite 4.2 8B",
    "bytedance-seed/seed-2.0-mini": "Seed 2 Mini",
    "upstage/solar-pro4": "Solar Pro 4",
    "mistralai/mistral-small-2603": "Mistral Small 2603",
    "reflection/beam-1.0-501b-a23b": "Beam 1.0",
    "nvidia/nemotron-3.5-super-vl": "Nemotron 3.5 Super VL",
    "liquid/lfm-2.5-24b-a2b": "LFM 2.5 24B",
    "anthropic/claude-sonnet-5.5": "Sonnet 5.5",
    "anthropic/claude-haiku-5.5": "Haiku 5.5",
    "anthropic/claude-opus-5.5": "Opus 5.5",
    "meta/muse-ember": "Muse Ember",
    "liquid/lfm-3-1.7b": "LFM 3 1.7B",
}


def _short_label(row: dict[str, Any]) -> str:
    model_id = str(row.get("openrouter_id") or "")
    name = SHORT_NAMES.get(model_id) or model_id.rsplit("/", 1)[-1]
    return f"{name} {float(row['avg_correctness']):.3f}"


def _board_size(rows: list[dict[str, Any]]) -> str:
    n_tasks = max((int(row.get("n_examples") or 0) for row in rows), default=0)
    return f"{len(rows)} models × {n_tasks} tasks"


def _plotable_rows(summaries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        row
        for row in summaries
        if row.get("pareto_status") in (PARETO_FRONTIER, PARETO_DOMINATED)
        and row.get("pareto_front") is not None
    ]


# Systematic alternating placements above and below points/curves to prevent collisions.
MODEL_LABEL_CONFIG: dict[str, tuple[int, int, str, str]] = {
    # Dense mid-tier cluster alternating above / below along the front:
    "google/gemma-4-31b-it": (-6, -10, "right", "top"),
    "meta/muse-spark-1.3-contributor": (8, -8, "left", "top"),
    "z-ai/glm-5.3-flash": (0, -12, "center", "top"),
    "deepseek/deepseek-v4-flash-0731": (0, 7, "center", "bottom"),
    "openai/gpt-5.6-luna": (6, -9, "left", "top"),
    "meta/muse-glimmer-30b": (6, 4, "left", "bottom"),
    "qwen/qwen3.8-27b": (8, 12, "left", "bottom"),
    # Lower clusters:
    # gpt-oss-120b (cheap/high) + gemma-4-31b (nearby right) previously both
    # labeled toward the gap between them → stacked at ~same SVG translate.
    "openai/gpt-oss-120b": (-2, 10, "right", "bottom"),
    "openai/gpt-oss-20b": (0, 7, "center", "bottom"),
    "upstage/solar-pro4": (-6, 5, "right", "bottom"),
    "upstage/solar-mini-4-5": (8, -8, "left", "top"),
    "qwen/qwen4-35b-a3b": (-6, -9, "right", "top"),
    "google/gemma-4-26b-a4b-it": (-6, 6, "right", "bottom"),
    "poolside/laguna-s-2.1": (6, 0, "left", "center"),
    "mistralai/mistral-small-2603": (6, 0, "left", "center"),
    # Laguna XS (left) + Seed Mini (right) were both labeled into the
    # mid-cost gap → unclear/overlapping near Gemma 4 31B.
    "poolside/laguna-xs-2.1": (-8, -10, "right", "top"),
    "bytedance-seed/seed-2.0-mini": (0, -12, "center", "top"),
    "ibm-granite/granite-4.2-8b": (6, -8, "left", "top"),
    "inception/mercury-2.5-preview": (6, 6, "left", "bottom"),
    "inception/mercury-3": (6, 6, "left", "bottom"),
    "minimax/minimax-m3": (0, 7, "center", "bottom"),
    "nvidia/nemotron-3.5-lightning": (6, 5, "left", "bottom"),
    "nvidia/nemotron-3-ultra-550b-a55b": (-8, -10, "right", "top"),
    # DeepSeek V4.1F (cheaper) + Nemotron Super were labeling into each other;
    # DeepSeek had no MODEL_LABEL_CONFIG entry (LABEL_OFFSETS fallback rightward).
    "deepseek/deepseek-v4.1-flash": (-10, 8, "right", "bottom"),
    "nvidia/nemotron-3-super-120b-a12b": (10, 8, "left", "bottom"),
    "google/gemini-3.5-flash-lite": (6, 0, "left", "center"),
    "x-ai/grok-4.6": (8, -12, "left", "top"),
    "z-ai/glm-5.3": (0, 7, "center", "bottom"),
    "reflection/beam-1.0-501b-a23b": (6, -8, "left", "top"),
    "nvidia/nemotron-3.5-super-vl": (-6, 8, "right", "bottom"),
    "liquid/lfm-2.5-24b-a2b": (6, 0, "left", "center"),
    "anthropic/claude-sonnet-5.5": (6, 10, "left", "bottom"),
    "anthropic/claude-haiku-5.5": (-8, 8, "right", "bottom"),
    "anthropic/claude-opus-5.5": (-8, -10, "right", "top"),
    "meta/muse-ember": (-8, -8, "right", "top"),
    "liquid/lfm-3-1.7b": (8, 4, "left", "bottom"),
    # Hydrogen sits just left of Sonnet; label below so it does not cover Sonnet's marker.
    "google/gemini-4-hydrogen": (-6, -10, "right", "top"),
    "google/gemini-4-neon": (0, 8, "center", "bottom"),
    "thinkingmachines/inkling-2-mini": (6, -8, "left", "top"),
    # 2026-12-19 board: Mistral 5 Nano and Muse Ember 1.1 sit on top of the Muse Spark 1.3
    # marker, so Nano goes above Spark and Ember goes to the right, below the frontier line.
    "mistralai/mistral-5-nano": (0, 20, "center", "bottom"),
    "meta/muse-ember-1.1": (-12, 12, "right", "bottom"),
    "mistralai/mistral-5-flash": (6, 9, "left", "bottom"),
    "google/gemini-helium": (0, -10, "center", "top"),
    "meta/muse-glimmer-1.5": (-7, -4, "right", "center"),
    "deepseek/deepseek-v4.1-flash-1214": (8, 2, "left", "center"),
    "prime-intellect/intellect-4": (6, -8, "left", "top"),
    "amazon/ergo-1.0": (-8, -6, "right", "top"),
    "qwen/qwen3.8-flash": (0, -12, "center", "top"),
    "openai/gpt-6-luna": (-6, 12, "right", "bottom"),
}

Y_AXIS_MIN = 0.52
Y_OOB_CLAMP = 0.524  # Clamps models below the visible y-axis to the bottom baseline


def _plot_y(row: dict[str, Any]) -> float:
    return max(float(row["avg_correctness"]), Y_OOB_CLAMP)


def _annotate_all_labels(ax: Any, rows: list[dict[str, Any]]) -> None:
    labeled = sorted(
        rows,
        key=lambda row: (float(row["avg_cost_per_example"]), float(row["avg_correctness"])),
    )
    for idx, row in enumerate(labeled):
        mid = str(row.get("openrouter_id") or "")
        if mid in MODEL_LABEL_CONFIG:
            dx, dy, ha, va = MODEL_LABEL_CONFIG[mid]
        else:
            dx, dy = LABEL_OFFSETS[idx % len(LABEL_OFFSETS)]
            ha = "left" if dx >= 0 else "right"
            va = "bottom" if dy >= 0 else "top"
        ax.annotate(
            _short_label(row),
            (float(row["avg_cost_per_example"]), _plot_y(row)),
            textcoords="offset points",
            xytext=(dx, dy),
            ha=ha,
            va=va,
            fontsize=7.5,
            fontweight="bold",
            color="#3c4043",
            zorder=10,
            path_effects=[pe.withStroke(linewidth=2.5, foreground="white")],
        )


def _style_cost_quality_axes(ax: Any, *, title: str) -> None:
    ax.set_xscale("log")
    ax.set_xlabel("Average cost per task (USD, log scale)")
    ax.set_ylabel("Average correctness (0–1)")
    ax.set_title(title)
    ax.set_ylim(0.52, 1.05)
    ax.grid(True, which="both", linestyle=":", linewidth=0.6, color="#dadce0")


def write_pareto_fronts_svg(summaries: list[dict[str, Any]], out_path: Path) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    rows = _plotable_rows(summaries)
    fronts = sorted({int(row["pareto_front"]) for row in rows})

    fig, ax = plt.subplots(figsize=(11.2, 7.2), dpi=120)
    for front_num in fronts:
        front_rows = [row for row in rows if int(row["pareto_front"]) == front_num]
        front_rows.sort(key=lambda row: float(row["avg_cost_per_example"]))
        color = OKABE_ITO[(front_num - 1) % len(OKABE_ITO)]
        costs = [float(row["avg_cost_per_example"]) for row in front_rows]
        correctness = [_plot_y(row) for row in front_rows]
        if len(front_rows) > 1:
            ax.plot(costs, correctness, color=color, linewidth=1.2, zorder=2 + front_num)
        ax.scatter(
            costs,
            correctness,
            s=56 if front_num == 1 else 44,
            c=color,
            zorder=3 + front_num,
            label=f"F{front_num}",
        )

    _annotate_all_labels(ax, rows)
    _style_cost_quality_axes(
        ax,
        title=f"WriterAgent eval-1 cost–quality Pareto fronts ({_board_size(rows)})",
    )
    ax.legend(frameon=False, loc="lower right", title="Front")
    fig.text(0.01, 0.01, FOOTNOTE, fontsize=7, color="#5f6368")
    fig.tight_layout(rect=(0, 0.04, 1, 1))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, format="svg")
    plt.close(fig)


def write_pareto_distance_svg(summaries: list[dict[str, Any]], out_path: Path) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    rows = _plotable_rows(summaries)
    distances = pareto_f1_distances(summaries)
    if not rows or not distances:
        raise ValueError("No eligible models for distance chart")

    f1_rows = sorted(
        (row for row in rows if int(row.get("pareto_front") or 0) == 1),
        key=lambda row: float(row["avg_cost_per_example"]),
    )
    dist_values = [distances[id(row)] for row in rows]

    fig, ax = plt.subplots(figsize=(11.2, 7.2), dpi=120)
    scatter = ax.scatter(
        [float(row["avg_cost_per_example"]) for row in rows],
        [_plot_y(row) for row in rows],
        s=52,
        c=dist_values,
        cmap="cividis",
        zorder=3,
    )
    if len(f1_rows) > 1:
        ax.plot(
            [float(row["avg_cost_per_example"]) for row in f1_rows],
            [_plot_y(row) for row in f1_rows],
            color="#1a73e8",
            linewidth=1.4,
            zorder=4,
            label="F1 frontier",
        )
    elif f1_rows:
        ax.scatter(
            [float(f1_rows[0]["avg_cost_per_example"])],
            [_plot_y(f1_rows[0])],
            s=70,
            facecolors="none",
            edgecolors="#1a73e8",
            linewidths=1.4,
            zorder=4,
            label="F1 frontier",
        )

    _annotate_all_labels(ax, rows)
    _style_cost_quality_axes(
        ax,
        title=f"WriterAgent eval-1 distance to F1 frontier ({_board_size(rows)})",
    )
    cbar = fig.colorbar(scatter, ax=ax, pad=0.02)
    cbar.set_label("Distance to F1 (normalized log-cost × correctness)")
    if f1_rows:
        ax.legend(frameon=False, loc="lower right")
    fig.text(
        0.01,
        0.01,
        FOOTNOTE + " Color = min point-to-segment distance to the F1 polyline.",
        fontsize=7,
        color="#5f6368",
    )
    fig.tight_layout(rect=(0, 0.04, 1, 1))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, format="svg")
    plt.close(fig)


def pareto_svg_names(date_tag: str) -> tuple[str, str]:
    """Dated SVG file names (a new name per refresh so cached copies are not reused)."""
    return f"pareto-fronts-{date_tag}.svg", f"pareto-distance-{date_tag}.svg"


def write_all_pareto_svgs(
    summaries: list[dict[str, Any]],
    *,
    docs_eval_dir: Path,
    date_tag: str | None = None,
) -> list[Path]:
    """Write fronts and distance SVGs named ``pareto-*-<date_tag>.svg`` (default: today)."""
    fronts_name, distance_name = pareto_svg_names(date_tag or datetime.date.today().isoformat())
    fronts_path = docs_eval_dir / fronts_name
    distance_path = docs_eval_dir / distance_name
    write_pareto_fronts_svg(summaries, fronts_path)
    write_pareto_distance_svg(summaries, distance_path)
    return [fronts_path, distance_path]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--in",
        dest="in_path",
        type=Path,
        default=SCRIPT_DIR / "benchmark_results.json",
    )
    parser.add_argument(
        "--out-dir",
        dest="out_dir",
        type=Path,
        default=SCRIPT_DIR.parent.parent / "docs" / "eval",
    )
    parser.add_argument(
        "--include-all",
        action="store_true",
        help="Do not exclude any models.",
    )
    parser.add_argument(
        "--exclude",
        help="Comma-separated model IDs to exclude (overrides DEFAULT_EXCLUDE).",
    )
    parser.add_argument(
        "--date",
        dest="date_tag",
        default=None,
        help="Date in the SVG file names (default: today, YYYY-MM-DD). Update doc links to match.",
    )
    args = parser.parse_args(argv)

    if args.include_all:
        exclude: frozenset[str] = frozenset()
    elif args.exclude is not None:
        exclude = frozenset(s.strip() for s in args.exclude.split(",") if s.strip())
    else:
        exclude = DEFAULT_EXCLUDE

    summaries = load_eligible_summaries(args.in_path, exclude=exclude)
    written = write_all_pareto_svgs(summaries, docs_eval_dir=args.out_dir, date_tag=args.date_tag)
    for path in written:
        print(f"Wrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
