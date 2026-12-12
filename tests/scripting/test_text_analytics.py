# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the high-quality spaCy text analytics helpers.

These require spaCy (and ideally textdescriptives) in the test environment.
They are skipped gracefully if the packages are not present.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from plugin.scripting import text_analytics as ta
from plugin.scripting.text_analytics_ui import format_text_analytics_result_for_display
from plugin.scripting.venv import text_analytics as vta


def test_text_analytics_template_import_works_without_uno():
    repo_root = str(Path(__file__).resolve().parents[2])
    script = """
import sys
class _BlockUno:
    def find_spec(self, fullname, path=None, target=None):
        if fullname in ("uno", "unohelper") or fullname.startswith("com."):
            raise ModuleNotFoundError(fullname)
        return None
sys.meta_path.insert(0, _BlockUno())
from plugin.framework.uno_bootstrap import register_alias_importer
from plugin.scripting.venv.sandbox_request import SandboxRequest
from plugin.scripting.venv.venv_sandbox import run_sandboxed_code
register_alias_importer()
out = run_sandboxed_code(SandboxRequest(
    code=(
        "from writeragent.scripting.text_analytics import run_text_analytics\\n"
        "result = callable(run_text_analytics)"
    ),
    timeout_sec=10,
))
assert out["status"] == "ok", out
assert out["result"] is True, out
assert "uno" not in sys.modules
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = repo_root
    proc = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr + proc.stdout


def test_loads_a_model_and_analyzes():
    # This should succeed as long as at least one model (xx_sent_ud_sm or en_*) is installed
    # in the environment running the tests.
    try:
        result = ta.analyze_text(
            "The quick brown fox jumps over the lazy dog. "
            "This is a second sentence for testing multilingual spaCy pipelines."
        )
    except RuntimeError as e:
        if "Could not load any suitable spaCy model" in str(e):
            pytest.skip("No spaCy model available for text analytics tests")
        raise
    except ImportError:
        pytest.skip("spacy package not installed in test environment")

    assert result["status"] == "ok"
    data = result["result"]
    assert isinstance(data, dict)
    # We should at least get entities and key_phrases lists (even if empty)
    assert "entities" in data
    assert "key_phrases" in data
    assert "meta" in data


def test_run_text_analytics_dispatcher():
    try:
        out = ta.run_text_analytics("full", "SpaCy delivers high quality multilingual NLP.")
    except RuntimeError as e:
        if "Could not load any suitable spaCy model" in str(e):
            pytest.skip("No spaCy model available for text analytics tests")
        raise
    except ImportError:
        pytest.skip("spacy package not installed in test environment")

    assert out["status"] == "ok"
    assert "result" in out


# --- Host-side (no model required) ---


def test_text_analytics_is_result_shapes():
    fullish = {"status": "ok", "result": {"readability": {}, "entities": [], "meta": {}}}
    assert ta.is_text_analytics_result(fullish) is True

    narrow = {"status": "ok", "result": {"entities": [{"text": "x", "label": "ORG"}]}}
    assert ta.is_text_analytics_result(narrow) is True

    not_ok = {"status": "error", "message": "boom"}
    assert ta.is_text_analytics_result(not_ok) is False

    junk = {"foo": "bar"}
    assert ta.is_text_analytics_result(junk) is False

    assert ta.is_text_analytics_result({"status": "ok", "helper": "diagnostics"}) is True
    assert ta.is_text_analytics_result({"status": "error", "helper": "check"}) is True
    assert ta.is_text_analytics_result(
        {"status": "error", "code": "TEXT_ANALYTICS_ERROR", "helper": "sentiment"}
    ) is True
    assert ta.is_text_analytics_result(
        {"status": "error", "code": "UNKNOWN_HELPER", "helper": "nope"}
    ) is True


def test_run_text_analytics_unknown_helper_is_an_error():
    out = ta.run_text_analytics("not_a_real_helper", "hello")
    assert out["status"] == "error"
    assert out["code"] == "UNKNOWN_HELPER"
    assert out["helper"] == "not_a_real_helper"
    assert ta.is_text_analytics_result(out) is True


def test_text_analytics_helper_names():
    from plugin.scripting.helper_registry import names

    text_names = names("text")
    for expected in ("full", "topics", "sentiment"):
        assert expected in text_names


def test_check_diagnostics():
    try:
        out = ta.check_diagnostics()
    except ImportError:
        pytest.skip("spacy package not installed in test environment")

    assert out["status"] in ("ok", "error")
    assert "scikit-learn" in out["text_analytics_install"]
    if out["status"] == "ok":
        assert "spacy_version" in out
        assert "has_textdescriptives" in out
        assert "models" in out
        assert isinstance(out["models"], list)
        assert isinstance(out["has_sklearn"], bool)
        assert "sklearn_version" in out


def test_check_diagnostics_non_string_lang_returns_dict():
    out = vta.check_diagnostics(lang=123)
    assert isinstance(out, dict)


def test_run_text_analytics_diagnostics_dispatch():
    try:
        out = ta.run_text_analytics("diagnostics")
    except ImportError:
        pytest.skip("spacy package not installed in test environment")

    assert out["status"] == "ok"
    assert "result" in out
    assert out["result"]["status"] in ("ok", "error")


# --- Topics (fancier analytics; sklearn optional) ---


def test_text_analytics_topics_result_shape():
    # Host-side shape test; doesn't require sklearn
    fake = {"status": "ok", "result": {"topics": [{"id": 0, "terms": ["budget", "revenue"]}], "assignments": []}}
    assert ta.is_text_analytics_result(fake) is True

    # The topics helper itself (will be skipped or return MISSING if no sklearn)
    try:
        out = ta.run_text_analytics("topics", "A long document about budgets and revenue forecasts for the next quarter. " * 5)
    except ImportError:
        pytest.skip("sklearn (or spacy) not available")
    assert out["status"] == "ok"
    res = out.get("result") or {}
    # Either real topics or the clear missing package signal
    assert "topics" in res or res.get("error") == "MISSING_PACKAGE"


def test_text_analytics_topics_accepts_list_for_sections():
    # Verify the dispatcher path for list input (used for section-aware topics)
    secs = [
        "Section one talks about annual revenue targets and overall company growth plans.",
        "Section two discusses project timelines, budget allocations and quarterly financial forecasting.",
        "Third section returns to financial forecasting with detailed statistical trend predictions.",
    ]
    try:
        out = ta.run_text_analytics("topics", secs)
    except ImportError:
        pytest.skip("sklearn not installed for topics test")
    assert out["status"] == "ok"
    res = out.get("result", {})
    if "error" not in res:
        assert "topics" in res
        assignments = res.get("assignments", [])
        assert len(assignments) == 3
        assert [a["section_index"] for a in assignments] == [0, 1, 2]
        meta = res.get("meta", {})
        assert meta["n_topics"] == len(res["topics"])


def test_report_html_escapes_markup():
    html = ta.text_analytics_report_html({"status": "ok", "result": {"key_phrases": [{"lemma": "<script>"}]}})
    assert "&lt;script&gt;" in html
    assert "<script>" not in html


def test_model_candidates_try_sent_once_and_ent_last():
    en_cands = vta._model_candidates("en")
    assert en_cands[0] == "en_core_web_sm"
    assert en_cands.count("xx_sent_ud_sm") == 1
    assert en_cands[-1] == "xx_ent_wiki_sm"

    none_cands = vta._model_candidates(None)
    assert none_cands == ["xx_sent_ud_sm", "xx_ent_wiki_sm"]
    assert vta._model_candidates(123) == ["xx_sent_ud_sm", "xx_ent_wiki_sm"]

    ja_cands = vta._model_candidates("ja")
    assert ja_cands[0] == "ja_core_news_sm"


def test_normalize_sentiment_label():
    for lab in ("positive", "1", "5", "POS"):
        assert vta._normalize_sentiment_label(lab) == "positive"
    for lab in ("0", "negative"):
        assert vta._normalize_sentiment_label(lab) == "negative"
    for lab in ("2", "3", "4"):
        assert vta._normalize_sentiment_label(lab) == "neutral"
    assert vta._normalize_sentiment_label("LABEL_1", num_labels=None) == "neutral"

    # num_labels = 2
    assert vta._normalize_sentiment_label("LABEL_0", num_labels=2) == "negative"
    assert vta._normalize_sentiment_label("LABEL_1", num_labels=2) == "positive"

    # num_labels = 3
    assert vta._normalize_sentiment_label("LABEL_0", num_labels=3) == "negative"
    assert vta._normalize_sentiment_label("LABEL_1", num_labels=3) == "neutral"
    assert vta._normalize_sentiment_label("LABEL_2", num_labels=3) == "positive"

    # num_labels = 5
    assert vta._normalize_sentiment_label("LABEL_0", num_labels=5) == "negative"
    assert vta._normalize_sentiment_label("LABEL_1", num_labels=5) == "negative"
    assert vta._normalize_sentiment_label("LABEL_2", num_labels=5) == "neutral"
    assert vta._normalize_sentiment_label("LABEL_3", num_labels=5) == "positive"
    assert vta._normalize_sentiment_label("LABEL_4", num_labels=5) == "positive"

    # star ratings
    assert vta._normalize_sentiment_label("1 star") == "negative"
    assert vta._normalize_sentiment_label("3 stars") == "neutral"
    assert vta._normalize_sentiment_label("5 stars") == "positive"

    # out-of-range label
    assert vta._normalize_sentiment_label("LABEL_9", num_labels=3) == "neutral"


def test_extract_sentiment_label_n_and_neutral_score(monkeypatch):
    vta._sentiment_pipeline.cache_clear()
    import types
    fake_transformers = types.ModuleType("transformers")
    recorded: dict[str, Any] = {}

    class FakePipeline:
        def __init__(self, task, model=None):
            recorded["task"] = task
            recorded["model"] = model
            self.model = types.SimpleNamespace(config=types.SimpleNamespace(num_labels=3))
            self.tokenizer = types.SimpleNamespace(model_max_length=512)
            self.call_count = 0

        def __call__(self, text, **kwargs):
            self.call_count += 1
            if self.call_count == 1:
                return [{"label": "LABEL_2", "score": 0.8}]
            return [{"label": "LABEL_1", "score": 0.9}]

    fake_transformers.pipeline = FakePipeline  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "transformers", fake_transformers)

    out = vta.run_text_analytics({"helper": "sentiment", "params": {"model": "org/custom"}}, ["good text", "middle text"])
    assert recorded["model"] == "org/custom"
    assert out["status"] == "ok"
    res = out["result"]
    assert res["per_section"][0]["label"] == "positive"
    assert res["per_section"][0]["score"] == 0.8
    assert res["per_section"][1]["label"] == "neutral"
    assert res["per_section"][1]["score"] == 0.0
    assert res["sentiment"]["score"] == 0.4
    assert res["sentiment"]["label"] == "positive"
    assert set(res["sentiment"]) == {"score", "label"}


def test_sentiment_pipeline_is_cached_and_single_string_has_no_section_index(monkeypatch):
    import types
    vta._sentiment_pipeline.cache_clear()
    fake_transformers = types.ModuleType("transformers")
    init_count = 0

    class FakePipeline:
        def __init__(self, task, model=None):
            nonlocal init_count
            init_count += 1
            self.model = types.SimpleNamespace(config=types.SimpleNamespace(num_labels=2))
            self.tokenizer = types.SimpleNamespace(model_max_length=512)

        def __call__(self, text, **kwargs):
            return [{"label": "LABEL_1", "score": 0.9}]

    fake_transformers.pipeline = FakePipeline  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "transformers", fake_transformers)

    # Two calls with the same model string construct the pipeline once
    vta._extract_sentiment(["hello world"], params={"model": "model-a"})
    assert init_count == 1
    vta._extract_sentiment(["hello again"], params={"model": "model-a"})
    assert init_count == 1

    # Third call with that model and a single string still has constructor count 1,
    # and overall keys are exactly score and label
    res3 = vta._extract_sentiment("single string text", params={"model": "model-a"})
    assert init_count == 1
    assert set(res3["overall"]) == {"score", "label"}

    # Fourth call with a different model string has constructor count 2
    vta._extract_sentiment(["new model test"], params={"model": "model-b"})
    assert init_count == 2


def test_dispatch_sentiment_uses_context_model_and_params_override(monkeypatch: pytest.MonkeyPatch) -> None:
    import types
    vta._sentiment_pipeline.cache_clear()
    fake_transformers = types.ModuleType("transformers")
    seen_models: list[str | None] = []

    class FakePipeline:
        def __init__(self, task, model=None):
            seen_models.append(model)
            self.model = types.SimpleNamespace(config=types.SimpleNamespace(num_labels=2))
            self.tokenizer = types.SimpleNamespace(model_max_length=512)

        def __call__(self, text, **kwargs):
            return [{"label": "LABEL_1", "score": 0.9}]

    fake_transformers.pipeline = FakePipeline  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "transformers", fake_transformers)

    res_ctx = vta.dispatch_text_analytics("sentiment", ["some longer text here"], {}, {"model": "org/ctx"})
    assert res_ctx["status"] == "ok"
    assert seen_models == ["org/ctx"]

    res_param = vta.dispatch_text_analytics("sentiment", ["some longer text here"], {"model": "org/param"}, {"model": "org/ctx"})
    assert res_param["status"] == "ok"
    assert seen_models == ["org/ctx", "org/param"]


def test_sentence_count_and_key_phrases_without_parser():
    class FakeDocNoAnnot:
        def has_annotation(self, name):
            return False

    doc1 = FakeDocNoAnnot()
    assert vta._sentence_count(doc1) == 0
    assert vta._extract_key_phrases(doc1) == []

    class FakeDocNotImpl:
        def has_annotation(self, name):
            return name == "DEP"

        @property
        def noun_chunks(self):
            raise NotImplementedError("E894")

    doc2 = FakeDocNotImpl()
    assert vta._extract_key_phrases(doc2) == []

    class FakeDocSentStart:
        def has_annotation(self, name):
            return name == "SENT_START"

        @property
        def sents(self):
            return ["one sentence"]

    doc3 = FakeDocSentStart()
    assert vta._sentence_count(doc3) == 1


def test_topics_meta_is_topic_count_not_section_count():
    docs = [
        "quantum physics particles energy mechanics theory physics quantum measurement state",
        "astronomy galaxy cosmos stars telescope nebula galaxy cosmos stars universe",
        "biology genetics dna organism cells evolution biology genetics cells mutation",
        "chemistry molecules reaction catalyst bonding organic chemistry molecules reaction compound",
        "geology rocks minerals tectonic earth crust geology rocks minerals mantle",
        "meteorology climate weather forecast cyclone atmosphere meteorology climate weather rain",
    ]
    res = vta.run_text_analytics({"helper": "topics", "params": {"n_topics": 4}}, docs)
    result = res.get("result", {})
    if result.get("error") == "MISSING_PACKAGE":
        pytest.skip("scikit-learn not available")
    assert res["status"] == "ok"
    topics = result.get("topics", [])
    assignments = result.get("assignments", [])
    meta = result.get("meta", {})
    assert len(topics) == 4
    assert meta["n_topics"] == 4
    assert meta["n_sections"] == 6
    assert len(assignments) == 6
    assert [a["section_index"] for a in assignments] == list(range(6))


def test_topics_skip_short_sections_keep_original_indexes():
    docs = [
        "quantum physics particles energy mechanics theory physics quantum measurement state",
        "too short",
        "astronomy galaxy cosmos stars telescope nebula galaxy cosmos stars universe",
    ]
    res = vta.run_text_analytics({"helper": "topics", "params": {"n_topics": 4}}, docs)
    result = res.get("result", {})
    if result.get("error") == "MISSING_PACKAGE":
        pytest.skip("scikit-learn not available")
    assert res["status"] == "ok"
    topics = result.get("topics", [])
    assignments = result.get("assignments", [])
    meta = result.get("meta", {})
    assert meta["n_sections"] == 3
    assert meta["n_topics"] == len(topics) == 2
    assert [a["section_index"] for a in assignments] == [0, 2]


def test_topics_all_short_keeps_first_section_only():
    docs = ["alpha beta gamma delta", "epsilon zeta eta theta"]
    res = vta.run_text_analytics({"helper": "topics", "params": {"n_topics": 4}}, docs)
    result = res.get("result", {})
    if result.get("error") == "MISSING_PACKAGE":
        pytest.skip("scikit-learn not available")
    assert res["status"] == "ok"
    err = result.get("error", "")
    assert not str(err).startswith("topic_model_failed")
    assignments = result.get("assignments", [])
    assert len(assignments) == 1
    assert assignments[0]["section_index"] == 0


def test_topics_caps_components_by_features():
    docs = [("alpha " * 8).strip()] * 8
    res = vta.run_text_analytics({"helper": "topics", "params": {"n_topics": 8}}, docs)
    result = res.get("result", {})
    if result.get("error") == "MISSING_PACKAGE":
        pytest.skip("scikit-learn not available")
    assert res["status"] == "ok"
    err = result.get("error", "")
    assert not str(err).startswith("topic_model_failed")
    assert result.get("meta", {}).get("n_topics") == 2
    assignments = result.get("assignments", [])
    assert len(assignments) == 8
    assert [a["section_index"] for a in assignments] == list(range(8))


def test_topics_note_is_visible_when_terms_are_insufficient():
    res = vta.run_text_analytics("topics", ["hello"])
    result = res.get("result", {})
    if result.get("error") == "MISSING_PACKAGE":
        pytest.skip("scikit-learn not available")
    assert result.get("note") == "insufficient distinct terms"
    assert result.get("topics") == []


def test_topic_model_failure_is_visible(monkeypatch):
    try:
        import sklearn.decomposition  # noqa: F401
    except ImportError:
        pytest.skip("scikit-learn not available")

    class Boom:
        def __init__(self, *args, **kwargs):
            pass

        def fit_transform(self, *args, **kwargs):
            raise RuntimeError("boom")

    monkeypatch.setattr("sklearn.decomposition.NMF", Boom)
    res = vta.run_text_analytics("topics", ["alpha beta gamma delta epsilon zeta eta theta " * 2])
    assert res["status"] == "ok"
    err = res.get("result", {}).get("error", "")
    assert "topic_model_failed" in err and "boom" in err


def test_topics_non_numeric_n_topics_is_topic_model_failed():
    try:
        import sklearn.decomposition  # noqa: F401
    except ImportError:
        pytest.skip("scikit-learn not available")

    text = "one two three four five six seven eight nine ten"
    res1 = vta._extract_topics(text, n_topics="auto")
    assert res1["topics"] == []
    assert res1.get("error", "").startswith("topic_model_failed:")

    res2 = vta._extract_topics(text, n_topics=["no"])
    assert res2["topics"] == []
    assert res2.get("error", "").startswith("topic_model_failed:")


def test_format_topics_missing_package_reads_inner_payload(monkeypatch):
    monkeypatch.setattr(
        vta,
        "_extract_topics",
        lambda text, n_topics=4: {
            "topics": [],
            "error": "MISSING_PACKAGE",
            "install_hint": "scikit-learn (part of the Data Analysis / EDA stack)",
            "install": "uv pip install scikit-learn",
        },
    )
    res = vta.run_text_analytics("topics", "alpha " * 40)
    assert res["status"] == "error"
    out = format_text_analytics_result_for_display("topics", res)
    expected = (
        "Topics: MISSING_PACKAGE\n\n"
        "scikit-learn (part of the Data Analysis / EDA stack)\n\n"
        "Suggested install: uv pip install scikit-learn"
    )
    assert out == expected


def test_format_topic_model_failed_has_no_install_hint():
    fake = {
        "status": "ok",
        "result": {
            "topics": [],
            "error": "topic_model_failed: boom",
        },
    }
    out = format_text_analytics_result_for_display("topics", fake)
    assert out == "Topics: topic_model_failed: boom"


def test_format_topics_insufficient_terms_has_no_install_hint():
    fake = {
        "status": "ok",
        "result": {
            "topics": [],
            "note": "insufficient distinct terms",
        },
    }
    out = format_text_analytics_result_for_display("topics", fake)
    assert out == "Topics: insufficient distinct terms"


def test_format_sentiment_missing_package_and_model_load():
    missing_dict = {
        "status": "error",
        "code": "TEXT_ANALYTICS_ERROR",
        "helper": "sentiment",
        "message": "MISSING_PACKAGE",
        "result": {
            "overall": {"score": 0.0, "label": "neutral"},
            "error": "MISSING_PACKAGE",
            "install_hint": "transformers (sentiment analysis)",
            "install": "uv pip install transformers torch",
            "detail": "ImportError: No module named 'transformers'",
        },
    }
    out_missing = format_text_analytics_result_for_display("sentiment", missing_dict)
    assert (
        "Sentiment: MISSING_PACKAGE (the transformers package or its dependencies could not be imported)"
        in out_missing
    )
    assert "transformers (sentiment analysis)" in out_missing
    assert "Suggested install: uv pip install transformers torch" in out_missing
    assert "Real error details from the worker process:\nImportError: No module named 'transformers'" in out_missing
    assert "Sentiment: neutral" not in out_missing

    load_dict = {
        "status": "error",
        "code": "TEXT_ANALYTICS_ERROR",
        "helper": "sentiment",
        "message": "MODEL_LOAD_FAILED",
        "result": {
            "overall": {"score": 0.0, "label": "neutral"},
            "error": "MODEL_LOAD_FAILED",
            "install_hint": "transformers model load failed",
            "install": "uv pip install torch",
            "detail": "OSError: model file corrupt",
        },
    }
    out_load = format_text_analytics_result_for_display("sentiment", load_dict)
    assert (
        "Sentiment: model load failed (package is present, but loading the model/tokenizer failed)"
        in out_load
    )
    assert "transformers model load failed" in out_load
    assert "Suggested install: uv pip install torch" in out_load
    assert "Real error details from the worker process:\nOSError: model file corrupt" in out_load
    assert "Sentiment: neutral" not in out_load


def test_format_diagnostics_inner_error_still_shows_install():
    diag = {
        "status": "ok",
        "result": {
            "status": "error",
            "message": "no python found",
            "python_used_by_worker": "/usr/bin/python3",
            "text_analytics_install": "uv pip install spacy",
        },
    }
    out = format_text_analytics_result_for_display("diagnostics", diag)
    assert "Diagnostics Error" in out
    assert "uv pip install spacy" in out


def test_format_diagnostics_reports_sklearn():
    data_installed = {
        "status": "ok",
        "result": {
            "has_sklearn": True,
            "sklearn_version": "1.2.3",
            "has_transformers": False,
            "has_torch": False,
        },
    }
    out_installed = format_text_analytics_result_for_display("diagnostics", data_installed)
    assert "scikit-learn: Installed" in out_installed
    assert "scikit-learn version: 1.2.3" in out_installed

    data_missing = {
        "status": "ok",
        "result": {
            "has_sklearn": False,
            "has_transformers": False,
            "has_torch": False,
        },
    }
    out_missing = format_text_analytics_result_for_display("diagnostics", data_missing)
    assert "scikit-learn: Missing" in out_missing
    assert "scikit-learn version" not in out_missing


def test_format_readability_bool_is_not_int():
    data = {
        "status": "ok",
        "result": {
            "readability": {"flag": True, "score": 1.5},
            "descriptive_stats": {"flag": False, "n_tokens": 3},
        },
    }
    out = format_text_analytics_result_for_display("readability", data)
    assert "flag: True" in out
    assert "score: 1.50" in out
    assert "flag: 1" not in out
    assert "flag: False" in out
    assert "n_tokens: 3" in out


def test_format_non_dict_is_no_result():
    assert format_text_analytics_result_for_display("readability", None) == "No result."
    assert format_text_analytics_result_for_display("readability", "x") == "No result."  # type: ignore[arg-type]


def test_format_display_appends_truncation_notice_when_present():
    base_result: dict[str, Any] = {
        "status": "ok",
        "result": {
            "entities": [{"text": "Alice", "label": "PERSON"}],
        },
    }
    plain_out = format_text_analytics_result_for_display("entities", base_result)
    assert "characters" not in plain_out

    truncated_result: dict[str, Any] = {
        "status": "ok",
        "result": {
            "entities": [{"text": "Alice", "label": "PERSON"}],
            "truncated": {
                "analyzed_chars": 1000000,
                "total_chars": 1250000,
                "hint": "Analysis used the first analyzed_chars of total_chars.",
            },
        },
    }
    trunc_out = format_text_analytics_result_for_display("entities", truncated_result)
    assert trunc_out.startswith(plain_out + "\n\n")
    assert "1000000" in trunc_out
    assert "1250000" in trunc_out


def test_html_table_ignores_overall_key():
    assert ta.text_analytics_report_html({"status": "ok", "result": {"overall": {"score": 0.4, "label": "positive"}}}) == ""
    assert "positive" in ta.text_analytics_report_html({"status": "ok", "result": {"sentiment": {"score": 0.4, "label": "positive"}}})


def test_payload_has_content_and_error():
    res_ok = {"status": "ok", "result": {"readability": {"flesch_reading_ease": 60}}}
    assert bool(ta.text_analytics_report_html(res_ok)) is True
    assert ta.text_analytics_payload_error(res_ok) is None

    res_empty_ents = {"status": "ok", "entities": []}
    assert ta.text_analytics_report_html(res_empty_ents) == ""
    assert ta.text_analytics_payload_error(res_empty_ents) is None

    res_note = {"status": "ok", "note": "no text"}
    assert ta.text_analytics_report_html(res_note) == ""
    assert ta.text_analytics_payload_error(res_note) == "no text"


class _FakeDoc:
    def __init__(self, text: str = "", ents: list[Any] | None = None, lang: str = "en") -> None:
        self.text = text
        self.ents = ents or []
        self.lang_ = lang

    def __len__(self) -> int:
        return 0

    def __iter__(self):
        return iter([])

    def has_annotation(self, name: str) -> bool:
        return False


class _FakeNlp:
    def __init__(self) -> None:
        self.meta: dict[str, Any] = {"name": "fake"}
        self.pipe_names: list[str] = []
        self.seen: str = ""

    def __call__(self, text: str) -> _FakeDoc:
        self.seen = text
        return _FakeDoc(text=text, ents=[], lang="en")


def test_long_text_is_truncated_not_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeNlp()
    monkeypatch.setattr(vta, "_load_nlp", lambda lang=None: fake)
    res = vta.run_text_analytics("entities", "x" * (vta._MAX_ANALYZED_CHARS + 10))
    assert res["status"] == "ok"
    assert len(fake.seen) == vta._MAX_ANALYZED_CHARS
    assert res["result"]["truncated"] == {
        "analyzed_chars": vta._MAX_ANALYZED_CHARS,
        "total_chars": vta._MAX_ANALYZED_CHARS + 10,
        "hint": "Analysis used the first analyzed_chars of total_chars.",
    }
    assert res["result"]["entities"] == []


def test_text_within_limit_has_no_truncation_note(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeNlp()
    monkeypatch.setattr(vta, "_load_nlp", lambda lang=None: fake)
    res = vta.run_text_analytics("entities", "short text")
    assert res["status"] == "ok"
    assert "truncated" not in res["result"]


def test_analyze_text_reports_truncation(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeNlp()
    monkeypatch.setattr(vta, "_load_nlp", lambda lang=None: fake)
    out = vta.analyze_text("y" * (vta._MAX_ANALYZED_CHARS + 1))
    assert out["status"] == "ok"
    assert out["result"]["truncated"]["total_chars"] == vta._MAX_ANALYZED_CHARS + 1


def test_as_sections_normalizes_strings_and_lists() -> None:
    assert vta._as_sections([" a ", "", "b"]) == (["a", "b"], True)
    assert vta._as_sections("  ") == ([], False)
    assert vta._as_sections("hi") == (["hi"], False)


def test_check_diagnostics_probes_torch_without_transformers(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("spacy")
    real_probe = vta._probe_package

    def fake_probe(pkg: str):
        if pkg == "transformers":
            return False, None
        if pkg == "torch":
            return True, "9.9.9"
        return real_probe(pkg)

    monkeypatch.setattr(vta, "_probe_package", fake_probe)
    out = vta.check_diagnostics()
    assert out["status"] == "ok"
    assert out["has_transformers"] is False
    assert out["has_torch"] is True
    assert out["torch_version"] == "9.9.9"


def test_extract_meta_uses_doc_lang() -> None:
    class DummyNlp:
        meta = {"name": "fake"}
        pipe_names: list[str] = []

    nlp = DummyNlp()

    class DummyDoc:
        def __init__(self, lang: str) -> None:
            self.lang_ = lang

    doc_en = DummyDoc("en")
    assert vta._extract_meta(nlp, doc_en, None)["lang"] == "en"

    doc_empty = DummyDoc("")
    assert vta._extract_meta(nlp, doc_empty, "de")["lang"] == "de"


def test_linguistic_profile_skips_empty_pos(monkeypatch: pytest.MonkeyPatch) -> None:
    import types

    t1 = types.SimpleNamespace(is_punct=False, is_space=False, pos_="NOUN")
    t2 = types.SimpleNamespace(is_punct=False, is_space=False, pos_="")

    class DummyDoc:
        def __iter__(self):
            return iter([t1, t2])

        def __len__(self) -> int:
            return 2

    doc = DummyDoc()

    class _Nlp:
        def __call__(self, text: str) -> DummyDoc:
            return doc

    monkeypatch.setattr(vta, "_load_nlp", lambda lang=None: _Nlp())
    monkeypatch.setattr(vta, "_extract_readability", lambda doc: ({}, {}))
    monkeypatch.setattr(vta, "_extract_entities", lambda doc: [])
    monkeypatch.setattr(vta, "_extract_key_phrases", lambda doc: [])
    monkeypatch.setattr(vta, "_sentence_count", lambda doc: 0)
    monkeypatch.setattr(vta, "_extract_meta", lambda nlp, doc, lang: {})

    res = vta.analyze_text("some text")
    assert res["result"]["linguistic_profile"]["pos_proportions"] == {"NOUN": 1.0}


def test_as_sections_skips_none():
    assert vta._as_sections([None, "  ", "hello", None]) == (["hello"], True)  # type: ignore[list-item]
    assert vta._as_sections([None]) == ([], True)  # type: ignore[list-item]


def test_extract_sentiment_passes_full_text_with_truncation(monkeypatch):
    import types

    vta._sentiment_pipeline.cache_clear()
    fake_transformers = types.ModuleType("transformers")
    seen: list[tuple[str, dict[str, Any]]] = []
    max_len_by_model = {"org/trunc": int(1e30), "org/small": 128}

    class FakePipeline:
        def __init__(self, task, model=None):
            self.model = types.SimpleNamespace(config=types.SimpleNamespace(num_labels=3))
            self.tokenizer = types.SimpleNamespace(model_max_length=max_len_by_model[model])

        def __call__(self, text, **kwargs):
            seen.append((text, kwargs))
            return [{"label": "LABEL_2", "score": 0.8}]

    fake_transformers.pipeline = FakePipeline  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "transformers", fake_transformers)

    long_text = "x" * 700
    vta._extract_sentiment([long_text], params={"model": "org/trunc"})
    vta._extract_sentiment([long_text], params={"model": "org/small"})
    assert seen == [
        (long_text, {"truncation": True, "max_length": 512}),
        (long_text, {"truncation": True, "max_length": 128}),
    ]


def test_load_nlp_keeps_pipeline_when_textdescriptives_setup_fails(monkeypatch):
    import types

    monkeypatch.setitem(sys.modules, "textdescriptives", types.ModuleType("textdescriptives"))

    class FakeNlp:
        pipe_names: list[str] = []

        def add_pipe(self, name: str) -> None:
            raise ValueError(f"[E002] Can't find factory for {name}")

    fake_nlp_instance = FakeNlp()
    load_calls: list[str] = []

    fake_spacy = types.ModuleType("spacy")

    def fake_load(name: str) -> FakeNlp:
        load_calls.append(name)
        return fake_nlp_instance

    fake_spacy.load = fake_load  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "spacy", fake_spacy)

    assert vta._load_nlp("en") is fake_nlp_instance
    assert len(load_calls) == 1
