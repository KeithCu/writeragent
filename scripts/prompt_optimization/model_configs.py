from __future__ import annotations

"""
Model definitions for multi-model DSPy/OpenRouter benchmarking.

Each model is identified by its **openrouter_id** (e.g. openai/gpt-oss-120b).
Prices are in USD per 1M tokens (OpenRouter ``pricing.prompt`` /
``pricing.completion`` × 1e6). Context windows are ``context_length``.
"""

from dataclasses import dataclass
from typing import Optional, Sequence


@dataclass(frozen=True)
class ModelConfig:
    """
    Static metadata for an LLM model used in benchmarking.

    - openrouter_id: OpenRouter model slug (the single identifier for API and CLI).
    - display_name: human-readable label for logs / tables.
    - context_window_tokens: advertised maximum context window (tokens).
    - input_cost_per_million: price for 1M input tokens (USD).
    - output_cost_per_million: price for 1M output tokens (USD).
    - notes: optional description.
    """

    openrouter_id: str
    display_name: str
    context_window_tokens: Optional[int]
    input_cost_per_million: float
    output_cost_per_million: float
    notes: Optional[str] = None


# Prices and context_length from OpenRouter GET /api/v1/models.
# gpt-6-luna, deepseek-v4.1-flash, MiMo, Ternary Bonsai, and Command A+
# were checked 2026-09-27 (pricing.prompt / pricing.completion × 1e6).
# Other rows keep the prior fetch. Default sweep is the whole MODELS list;
# gold-only ids, if any, stay in MODELS but leave get_default_models().
MODELS: list[ModelConfig] = [
    ModelConfig(
        openrouter_id="openai/gpt-oss-120b",
        display_name="OpenAI: gpt-oss-120b",
        context_window_tokens=131_072,
        input_cost_per_million=0.037,
        output_cost_per_million=0.17,
        notes="OpenAI open-weight 117B MoE (5.1B active); high-reasoning agentic default.",
    ),
    ModelConfig(
        openrouter_id="openai/gpt-oss-20b",
        display_name="OpenAI: gpt-oss-20b",
        context_window_tokens=131_072,
        input_cost_per_million=0.03,
        output_cost_per_million=0.13,
        notes="OpenAI open-weight 21B MoE (3.6B active); cheap small sibling of 120B.",
    ),
    ModelConfig(
        openrouter_id="openai/gpt-6-luna",
        display_name="OpenAI: GPT-6 Luna",
        context_window_tokens=1_050_000,
        input_cost_per_million=0.1,
        output_cost_per_million=0.5,
        notes="OpenAI GPT-6 Luna; replaces GPT-5.6 Luna in this catalog.",
    ),
    ModelConfig(
        openrouter_id="google/gemini-3.5-flash-lite",
        display_name="Google: Gemini 3.5 Flash Lite",
        context_window_tokens=1_048_576,
        input_cost_per_million=0.3,
        output_cost_per_million=2.5,
        notes="Google lite Flash for cheap focused subagent tasks. Eval routes to native Google (gemini-3.5-flash-lite) when EVAL_GEMINI_API_KEY or GEMINI_API_KEY is set.",
    ),
    ModelConfig(
        openrouter_id="google/gemma-4-31b-it",
        display_name="Google: Gemma 4 31B",
        context_window_tokens=262_144,
        input_cost_per_million=0.09,
        output_cost_per_million=0.34,
        notes="Google DeepMind 30.7B dense multimodal model with native tools and reasoning.",
    ),
    ModelConfig(
        openrouter_id="google/gemma-4-26b-a4b-it",
        display_name="Google: Gemma 4 26B A4B",
        context_window_tokens=262_144,
        input_cost_per_million=0.07,
        output_cost_per_million=0.34,
        notes="Google DeepMind 25.2B/3.8B active MoE; near-31B quality at low compute cost.",
    ),
    ModelConfig(
        openrouter_id="nvidia/nemotron-3.5-lightning",
        display_name="NVIDIA: Nemotron 3.5 Lightning",
        context_window_tokens=262_144,
        input_cost_per_million=0.08,
        output_cost_per_million=0.2,
        notes="NVIDIA 30B/3B-active MoE; paid replacement for the Super :free slot.",
    ),
    ModelConfig(
        openrouter_id="inception/mercury-2.5-preview",
        display_name="Inception: Mercury 2.5 Preview",
        context_window_tokens=260_000,
        input_cost_per_million=0.25,
        output_cost_per_million=0.75,
        notes="Inception reasoning diffusion LLM v2.5; standard pricing ($0.25/$0.75); replaces mercury-2.",
    ),
    ModelConfig(
        openrouter_id="inception/mercury-3",
        display_name="Inception: Mercury 3",
        context_window_tokens=1_000_000,
        input_cost_per_million=0.1,
        output_cost_per_million=0.35,
        notes="Inception reasoning diffusion LLM v3; replaces mercury-2.5-preview on the eval-1 board.",
    ),
    ModelConfig(
        openrouter_id="google/gemini-4-hydrogen",
        display_name="Google: Gemini 4 Hydrogen",
        context_window_tokens=1_048_576,
        input_cost_per_million=1.5,
        output_cost_per_million=7.5,
        notes="Gemini 4 Hydrogen (g40f); replaces Gemini 3.8 Flash. Prices from OpenRouter 2026-11-22. Eval routes to native Google when EVAL_GEMINI_API_KEY or GEMINI_API_KEY is set.",
    ),
    ModelConfig(
        openrouter_id="google/gemini-4-neon",
        display_name="Google: Gemini 4 Neon",
        context_window_tokens=1_048_576,
        input_cost_per_million=3.0,
        output_cost_per_million=15.0,
        notes="Gemini 4 Neon. Prices from OpenRouter 2026-11-22. Eval routes to native Google when EVAL_GEMINI_API_KEY or GEMINI_API_KEY is set.",
    ),
    ModelConfig(
        openrouter_id="thinkingmachines/inkling-2-mini",
        display_name="Thinking Machines: Inkling 2 Mini",
        context_window_tokens=1_048_576,
        input_cost_per_million=0.075,
        output_cost_per_million=0.3,
        notes="Thinking Machines Inkling 2 Mini. Prices from OpenRouter 2026-11-22.",
    ),
    ModelConfig(
        openrouter_id="x-ai/grok-4.6",
        display_name="SpaceXAI: Grok 4.6",
        context_window_tokens=500_000,
        input_cost_per_million=2.0,
        output_cost_per_million=6.0,
        notes="SpaceXAI Grok 4.6; replaces retired grok-4.1-fast (4.6 only).",
    ),
    ModelConfig(
        openrouter_id="meta/muse-glimmer-30b",
        display_name="Meta: Muse Glimmer 30B",
        context_window_tokens=131_072,
        input_cost_per_million=0.3,
        output_cost_per_million=1.2,
        notes="Meta dense 30B multimodal; distilled Spark for consumer-hardware agents.",
    ),
    ModelConfig(
        openrouter_id="meta/muse-spark-1.3-contributor",
        display_name="Meta: Muse Spark 1.3 Contributor",
        context_window_tokens=1_048_576,
        input_cost_per_million=0.1,
        output_cost_per_million=0.2,
        notes="Meta Spark 1.3 contributor tier; replaces spark-1.2-contributor.",
    ),
    ModelConfig(
        openrouter_id="poolside/laguna-s-2.1",
        display_name="Poolside: Laguna S 2.1",
        context_window_tokens=1_048_576,
        input_cost_per_million=0.09,
        output_cost_per_million=0.18,
        notes="Poolside 118B/8B-active coding agent; paid (not :free).",
    ),
    ModelConfig(
        openrouter_id="poolside/laguna-xs-2.1",
        display_name="Poolside: Laguna XS 2.1",
        context_window_tokens=262_144,
        input_cost_per_million=0.06,
        output_cost_per_million=0.12,
        notes="Poolside compact ~30B coding/agent model; cheap fast subagent tier.",
    ),
    ModelConfig(
        openrouter_id="qwen/qwen3.8-27b",
        display_name="Qwen: Qwen3.8 27B",
        context_window_tokens=1_000_000,
        input_cost_per_million=0.425,
        output_cost_per_million=2.55,
        notes="Qwen 3.8 dense 27B VLM; the default-set Qwen (replaces the 3.5 family).",
    ),
    ModelConfig(
        openrouter_id="qwen/qwen3.8-flash",
        display_name="Qwen: Qwen3.8 Flash",
        context_window_tokens=1_000_000,
        input_cost_per_million=0.15,
        output_cost_per_million=0.47,
        notes="Qwen 3.8 Flash 125B/6B-active MoE with 1M context; replaces 3.7 Flash.",
    ),
    ModelConfig(
        openrouter_id="z-ai/glm-5.3-flash",
        display_name="Z.ai: GLM 5.3 Flash",
        context_window_tokens=1_310_720,
        input_cost_per_million=0.075,
        output_cost_per_million=0.25,
        notes="Z.ai GLM 5.3 Flash fast/cheap tier with 1.31M context and tools.",
    ),
    ModelConfig(
        openrouter_id="upstage/solar-pro4",
        display_name="Upstage: Solar Pro 4",
        context_window_tokens=524_288,
        input_cost_per_million=0.03,
        output_cost_per_million=0.12,
        notes="Upstage Solar Pro 4; ultra-low cost document/agent specialist.",
    ),
    ModelConfig(
        openrouter_id="upstage/solar-mini-4-5",
        display_name="Upstage: Solar Mini 4.5",
        context_window_tokens=524_288,
        input_cost_per_million=0.01,
        output_cost_per_million=0.04,
        notes="Upstage Solar Mini 4.5. Prices from OpenRouter 2026-12-06.",
    ),
    ModelConfig(
        openrouter_id="thinkingmachines/inkling-2-small",
        display_name="Thinking Machines: Inkling 2 Small",
        context_window_tokens=1_048_576,
        input_cost_per_million=0.15,
        output_cost_per_million=0.5,
        notes="Thinking Machines Inkling 2 Small. Prices from OpenRouter 2026-12-06.",
    ),
    ModelConfig(
        openrouter_id="qwen/qwen4-35b-a3b",
        display_name="Qwen: Qwen4 35B A3B",
        context_window_tokens=1_048_576,
        input_cost_per_million=0.06,
        output_cost_per_million=0.36,
        notes="Qwen4 35B A3B; small enough to run locally. Prices from OpenRouter 2026-12-06.",
    ),
    ModelConfig(
        openrouter_id="meta/muse-glimmer-1.5",
        display_name="Meta: Muse Glimmer 1.5",
        context_window_tokens=1_048_576,
        input_cost_per_million=0.30,
        output_cost_per_million=1.20,
        notes="Meta Muse Glimmer 1.5; replaces muse-glimmer-30b. Prices from OpenRouter 2026-12-19.",
    ),
    ModelConfig(
        openrouter_id="meta/muse-ember-1.1",
        display_name="Meta: Muse Ember 1.1",
        context_window_tokens=1_048_576,
        input_cost_per_million=0.07,
        output_cost_per_million=0.35,
        notes="Meta Muse Ember 1.1; replaces muse-ember. Prices from OpenRouter 2026-12-19.",
    ),
    ModelConfig(
        openrouter_id="google/gemini-helium",
        display_name="Google: Gemini Helium",
        context_window_tokens=1_048_576,
        input_cost_per_million=1.50,
        output_cost_per_million=7.50,
        notes="Google Gemini Helium; replaces gemini-4-hydrogen. Prices from OpenRouter 2026-12-19. Eval routes to native Google when EVAL_GEMINI_API_KEY or GEMINI_API_KEY is set.",
    ),
    ModelConfig(
        openrouter_id="mistralai/mistral-5-nano",
        display_name="Mistral: Mistral 5 Nano",
        context_window_tokens=1_048_576,
        input_cost_per_million=0.042,
        output_cost_per_million=0.12,
        notes="Mistral 5 Nano; replaces mistral-small-2603 alongside mistral-5-flash. Prices from OpenRouter 2026-12-19.",
    ),
    ModelConfig(
        openrouter_id="mistralai/mistral-5-flash",
        display_name="Mistral: Mistral 5 Flash",
        context_window_tokens=1_048_576,
        input_cost_per_million=0.084,
        output_cost_per_million=0.24,
        notes="Mistral 5 Flash; replaces mistral-small-2603 alongside mistral-5-nano. Prices from OpenRouter 2026-12-19.",
    ),
    ModelConfig(
        openrouter_id="deepseek/deepseek-v4.1-flash-1214",
        display_name="DeepSeek: DeepSeek V4.1 Flash 1214",
        context_window_tokens=1_048_576,
        input_cost_per_million=0.15,
        output_cost_per_million=0.60,
        notes="DeepSeek V4.1 Flash 1214; replaces deepseek-v4.1-flash. Prices from OpenRouter 2026-12-19.",
    ),
    ModelConfig(
        openrouter_id="prime-intellect/intellect-4",
        display_name="Prime Intellect: INTELLECT-4",
        context_window_tokens=1_048_576,
        input_cost_per_million=0.10,
        output_cost_per_million=0.40,
        notes="Prime Intellect INTELLECT-4. Prices from OpenRouter 2026-12-19.",
    ),
    ModelConfig(
        openrouter_id="amazon/ergo-1.0",
        display_name="Amazon: Ergo 1.0",
        context_window_tokens=1_048_576,
        input_cost_per_million=1.0,
        output_cost_per_million=3.0,
        notes="Amazon Ergo 1.0. Prices from OpenRouter 2026-12-06.",
    ),
    ModelConfig(
        openrouter_id="ibm-granite/granite-4.2-8b",
        display_name="IBM: Granite 4.2 8B",
        context_window_tokens=131_072,
        input_cost_per_million=0.1,
        output_cost_per_million=0.15,
        notes="IBM Granite 4.2 8B compact enterprise agent model with native tools.",
    ),
    ModelConfig(
        openrouter_id="mistralai/mistral-small-2603",
        display_name="Mistral: Mistral Small 4",
        context_window_tokens=262_144,
        input_cost_per_million=0.15,
        output_cost_per_million=0.6,
        notes="Mistral Small 4 release with native tool calling and concise output.",
    ),
    ModelConfig(
        openrouter_id="bytedance-seed/seed-2.0-mini",
        display_name="ByteDance Seed: Seed 2.0 Mini",
        context_window_tokens=262_144,
        input_cost_per_million=0.1,
        output_cost_per_million=0.4,
        notes="ByteDance fast cost-efficient 262k context agent model.",
    ),
    ModelConfig(
        openrouter_id="minimax/minimax-m3",
        display_name="MiniMax: MiniMax M3",
        context_window_tokens=1_048_576,
        input_cost_per_million=0.3,
        output_cost_per_million=1.2,
        notes="MiniMax multimodal 1M-context agent/coding model; replaces M2.7.",
    ),
    ModelConfig(
        openrouter_id="deepseek/deepseek-v4.1-flash",
        display_name="DeepSeek: DeepSeek V4.1 Flash",
        context_window_tokens=1_048_576,
        input_cost_per_million=0.035,
        output_cost_per_million=0.29,
        notes="DeepSeek V4.1 Flash. V4 Flash 0731 is no longer in this catalog.",
    ),
    ModelConfig(
        openrouter_id="nvidia/nemotron-3-ultra-550b-a55b",
        display_name="NVIDIA: Nemotron 3 Ultra 550B",
        context_window_tokens=262_144,
        input_cost_per_million=0.625,
        output_cost_per_million=3.125,
        notes="NVIDIA Nemotron 3 Ultra 550B; paid OpenRouter catalog (2026-09-12).",
    ),
    ModelConfig(
        openrouter_id="nvidia/nemotron-3-super-120b-a12b",
        display_name="NVIDIA: Nemotron 3 Super 120B",
        context_window_tokens=262_144,
        input_cost_per_million=0.085,
        output_cost_per_million=0.4,
        notes="NVIDIA Nemotron 3 Super 120B; paid OpenRouter id (not :free).",
    ),
    ModelConfig(
        openrouter_id="xiaomi/mimo-v2.6-flash",
        display_name="Xiaomi: MiMo-V2.6-Flash",
        context_window_tokens=1_048_576,
        input_cost_per_million=0.14,
        output_cost_per_million=0.28,
        notes="Xiaomi MiMo-V2.6-Flash. Not the UltraSpeed variant.",
    ),
    ModelConfig(
        openrouter_id="xiaomi/mimo-v2.6-pro",
        display_name="Xiaomi: MiMo-V2.6-Pro",
        context_window_tokens=1_050_000,
        input_cost_per_million=0.435,
        output_cost_per_million=0.87,
        notes="Xiaomi MiMo-V2.6-Pro. Not the UltraSpeed variant.",
    ),
    ModelConfig(
        openrouter_id="prism-ml/ternary-bonsai-2-27b",
        display_name="PrismML: Ternary Bonsai 2 27B",
        context_window_tokens=262_144,
        input_cost_per_million=0.075,
        output_cost_per_million=0.5,
        notes="PrismML Ternary Bonsai 2 27B.",
    ),
    ModelConfig(
        openrouter_id="cohere/command-a-plus",
        display_name="Cohere: Command A+",
        context_window_tokens=192_000,
        input_cost_per_million=0.3,
        output_cost_per_million=1.5,
        notes="Cohere Command A+. Not Command A (non-plus).",
    ),
    ModelConfig(
        openrouter_id="reflection/beam-1.0-501b-a23b",
        display_name="Reflection: Beam 1.0 501B A23B",
        context_window_tokens=1_048_576,
        input_cost_per_million=0.25,
        output_cost_per_million=1.0,
        notes="Reflection Beam 1.0 (501B MoE, 23B active); new open-weight Apache-2.0 model (2026-10-16). https://huggingface.co/blog/reflection-beam",
    ),
    ModelConfig(
        openrouter_id="nvidia/nemotron-3.5-super-vl",
        display_name="NVIDIA: Nemotron 3.5 Super VL",
        context_window_tokens=1_048_576,
        input_cost_per_million=0.15,
        output_cost_per_million=0.5,
        notes="NVIDIA Nemotron 3.5 Super VL; paid OpenRouter id (not :free).",
    ),
    ModelConfig(
        openrouter_id="liquid/lfm-2.5-24b-a2b",
        display_name="Liquid: LFM 2.5 24B A2B",
        context_window_tokens=128_000,
        input_cost_per_million=0.05,
        output_cost_per_million=0.7,
        notes="Liquid LFM 2.5 24B (2B active).",
    ),
    ModelConfig(
        openrouter_id="anthropic/claude-haiku-5.5",
        display_name="Anthropic: Claude Haiku 5.5",
        context_window_tokens=1_000_000,
        input_cost_per_million=0.10,
        output_cost_per_million=0.50,
        notes="Claude Haiku 5.5. Eval routes to native Anthropic (claude-haiku-5-5) when EVAL_ANTHROPIC_API_KEY is set. Prices from OpenRouter 2026-11-11.",
    ),
    ModelConfig(
        openrouter_id="anthropic/claude-sonnet-5.5",
        display_name="Anthropic: Claude Sonnet 5.5",
        context_window_tokens=1_000_000,
        input_cost_per_million=2.00,
        output_cost_per_million=10.00,
        notes="Claude Sonnet 5.5. Eval routes to native Anthropic (claude-sonnet-5-5) when EVAL_ANTHROPIC_API_KEY is set. Prices from OpenRouter 2026-11-11.",
    ),
    ModelConfig(
        openrouter_id="anthropic/claude-opus-5.5",
        display_name="Anthropic: Claude Opus 5.5",
        context_window_tokens=1_000_000,
        input_cost_per_million=4.00,
        output_cost_per_million=20.00,
        notes="Claude Opus 5.5. Eval routes to native Anthropic (claude-opus-5-5) when EVAL_ANTHROPIC_API_KEY is set. Prices from OpenRouter 2026-11-11.",
    ),
    ModelConfig(
        openrouter_id="meta/muse-ember",
        display_name="Meta: Muse Ember",
        context_window_tokens=1_048_576,
        input_cost_per_million=0.10,
        output_cost_per_million=0.50,
        notes="Meta Muse Ember. Prices from OpenRouter 2026-11-11.",
    ),
    ModelConfig(
        openrouter_id="liquid/lfm-3-1.7b",
        display_name="Liquid: LFM 3 1.7B",
        context_window_tokens=262_144,
        input_cost_per_million=0.08,
        output_cost_per_million=0.20,
        notes="Liquid LFM 3 1.7B. Prices from OpenRouter 2026-11-11.",
    ),
]

# Smoke / optimize / run_eval.py student. :nitro is OpenRouter routing
# (same slug as plugin.framework.default_models); pricing uses gpt-oss-120b.
DEFAULT_EVAL_STUDENT_MODEL = "openai/gpt-oss-120b:nitro"
# Teacher for --generate-golds (catalog model; not Sonnet).
DEFAULT_GOLD_MODEL = "openai/gpt-6-luna"

# Model IDs that are only used for gold generation, not in default multi-eval sweep.
GOLD_ONLY_MODEL_IDS: frozenset[str] = frozenset()


MODEL_BY_ID: dict[str, ModelConfig] = {m.openrouter_id: m for m in MODELS}

MODEL_ALIASES: dict[str, str] = {
    "inception/mercury-2.5": "inception/mercury-2.5-preview",
}


def get_default_models() -> Sequence[ModelConfig]:
    """
    Return the default ordered list of models for benchmarking.

    Excludes gold-only models so typical multi_eval runs stay cheap.
    """
    return [m for m in MODELS if m.openrouter_id not in GOLD_ONLY_MODEL_IDS]
