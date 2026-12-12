# WriterAgent - fuzzy web research cache matching tests

import sys
import threading
from unittest.mock import MagicMock, patch

import pytest

from plugin.chatbot.web_research_cache import (
    _read_doc_char_locale,
    _research_cache_embedding_backfill_worker,
    find_fuzzy_research_match,
    format_research_cache_key,
    lookup_research_cache,
    parse_research_cache_key,
    research_cache_similarity,
    resolve_research_locale,
    stem_set_from_word_key,
    stem_word,
    store_research_cache_embeddings,
)
from plugin.embeddings.embedding_client import EmbeddingBatch
from plugin.tests.testing_utils import DisposedException

SPACE_ELEVATOR_KEY_1 = (
    "challenges concept conclusion dynamics elevator energy engineering focusing including "
    "introduction materials physical physicists physics principles produce references requirements "
    "sections space strength technical urls with"
)
@pytest.fixture(autouse=True)
def _fresh_research_fluff_cache():
    from plugin.chatbot.web_research_cache import clear_research_fluff_words_cache

    clear_research_fluff_words_cache()
    yield
    clear_research_fluff_words_cache()


@pytest.fixture(autouse=True)
def _real_snowball_stemmer():
    """test_linguistic_index.py mocks sys.modules['snowballstemmer']; clear cache and restore."""
    from plugin.chatbot import web_research_cache as wrc

    sm = sys.modules.get("snowballstemmer")
    if isinstance(sm, MagicMock):
        del sys.modules["snowballstemmer"]
        import snowballstemmer  # noqa: F401
    wrc._STEMMER_CACHE.clear()
    yield
    wrc._STEMMER_CACHE.clear()


SPACE_ELEVATOR_KEY_2 = (
    "aspects authoritative candidates carbon challenges cite climber concept distribution dynamics "
    "elevator energy engineering equations focusing geostationary graphene inclusion major material "
    "mechanics nanotubes orbit orbital physicists physics power references relevant required "
    "requirements space stability strength technical tensile tension tether velocity"
)


def test_stem_collapses_material_and_requirement_variants():
    assert stem_word("english", "materials") == stem_word("english", "material")
    assert stem_word("english", "requirements") == stem_word("english", "required")


def test_stem_word_serializes_shared_pure_python_stemmer():
    """Concurrent research must not enter stemWord on the shared instance together."""
    from plugin.chatbot import web_research_cache as wrc

    class _Stemmer:
        def __init__(self) -> None:
            self.inside = threading.Event()
            self.allow_finish = threading.Event()
            self.calls = 0
            self.max_in = 0
            self._in = 0
            self._guard = threading.Lock()

        def stemWord(self, token: str) -> str:
            with self._guard:
                self._in += 1
                self.calls += 1
                self.max_in = max(self.max_in, self._in)
                call_n = self.calls
            try:
                if call_n == 1:
                    self.inside.set()
                    self.allow_finish.wait(timeout=2)
                return token[:4]
            finally:
                with self._guard:
                    self._in -= 1

    fake = _Stemmer()
    wrc._STEMMER_CACHE["english"] = fake
    second_entered = threading.Event()

    def _run_second() -> None:
        second_entered.set()
        stem_word("english", "required")

    first = threading.Thread(target=lambda: stem_word("english", "materials"))
    second = threading.Thread(target=_run_second)
    first.start()
    assert fake.inside.wait(timeout=2)
    second.start()
    assert second_entered.wait(timeout=2)
    # The second caller is inside stem_word and blocked on the lock, so
    # stemWord has not run again.
    second.join(timeout=0.2)
    assert second.is_alive()
    assert fake.calls == 1
    fake.allow_finish.set()
    first.join(timeout=2)
    second.join(timeout=2)
    assert not first.is_alive()
    assert not second.is_alive()
    assert fake.calls == 2
    assert fake.max_in == 1


def test_space_elevator_keys_fuzzy_match_at_40_percent():
    query_stems = stem_set_from_word_key(SPACE_ELEVATOR_KEY_2, "english")
    match = find_fuzzy_research_match(
        query_stems,
        [SPACE_ELEVATOR_KEY_1],
        snowball_lang="english",
        jaccard_min=0.40,
        min_overlap=8,
    )
    assert match is not None
    matched_key, score = match
    assert matched_key == SPACE_ELEVATOR_KEY_1
    assert score >= 0.40


def test_pizza_key_does_not_fuzzy_match_space_elevator():
    pizza_key = "heights madison pizza"
    query_stems = stem_set_from_word_key(pizza_key, "english")
    match = find_fuzzy_research_match(
        query_stems,
        [SPACE_ELEVATOR_KEY_1],
        snowball_lang="english",
        jaccard_min=0.40,
        min_overlap=8,
    )
    assert match is None


def test_lang_prefixed_cache_keys_round_trip():
    raw = format_research_cache_key("french", "bonjour monde")
    assert parse_research_cache_key(raw) == ("french", "bonjour monde")
    assert parse_research_cache_key("legacy english words") == ("english", "legacy english words")


def test_deep_and_shallow_cache_keys_do_not_cross_match(tmp_path):
    from plugin.chatbot.web_research_cache import _same_mode_and_lang
    from plugin.contrib.smolagents.default_tools import _web_cache_set

    words = "elevator physics space"
    shallow = format_research_cache_key("english", words)
    deep = format_research_cache_key("english", words, mode="deep")
    assert shallow == "english|elevator physics space"
    assert deep == "deep|english|elevator physics space"
    assert _same_mode_and_lang(shallow, mode="", snowball_lang="english") == words
    assert _same_mode_and_lang(shallow, mode="deep", snowball_lang="english") is None
    assert _same_mode_and_lang(deep, mode="deep", snowball_lang="english") == words
    assert _same_mode_and_lang(deep, mode="", snowball_lang="english") is None
    assert parse_research_cache_key(deep) == ("english", words)
    assert format_research_cache_key("english", "", mode="deep") == ""

    db_file = str(tmp_path / "both.db")
    _web_cache_set(db_file, "research", words, "BARE", 50 * 1024 * 1024)
    _web_cache_set(db_file, "research", shallow, "PREFIXED", 50 * 1024 * 1024)
    _web_cache_set(db_file, "research", deep, "DEEP", 50 * 1024 * 1024)

    # Shallow exact order stays bare, then language-prefixed. Deep is not in that list.
    bare_hit = lookup_research_cache(db_file, words, "english", 30, 40, 1, embedding_percent=40)
    assert bare_hit is not None
    assert bare_hit[3] == "BARE"

    deep_hit = lookup_research_cache(db_file, words, "english", 30, 40, 1, embedding_percent=40, mode="deep")
    assert deep_hit is not None
    assert deep_hit[3] == "DEEP"
    assert deep_hit[1] == deep

    shallow_only = str(tmp_path / "shallow.db")
    _web_cache_set(shallow_only, "research", shallow, "PREFIXED", 50 * 1024 * 1024)
    _web_cache_set(shallow_only, "research", words, "BARE", 50 * 1024 * 1024)
    assert lookup_research_cache(shallow_only, words, "english", 30, 40, 1, embedding_percent=40, mode="deep") is None

    deep_only = str(tmp_path / "deep.db")
    _web_cache_set(deep_only, "research", deep, "DEEP", 50 * 1024 * 1024)
    assert lookup_research_cache(deep_only, words, "english", 30, 40, 1, embedding_percent=40) is None


def test_deep_and_shallow_fuzzy_and_embedding_stay_in_mode(tmp_path):
    from plugin.contrib.smolagents.default_tools import _web_cache_set

    shallow_key = format_research_cache_key("english", SPACE_ELEVATOR_KEY_1)
    deep_key = format_research_cache_key("english", SPACE_ELEVATOR_KEY_1, mode="deep")

    shallow_db = str(tmp_path / "fuzzy_shallow.db")
    _web_cache_set(shallow_db, "research", shallow_key, "shallow elevator", 50 * 1024 * 1024)
    shallow_hit = lookup_research_cache(shallow_db, SPACE_ELEVATOR_KEY_2, "english", 30, 40, 8, embedding_percent=40)
    assert shallow_hit is not None
    assert shallow_hit[0] == "hit_fuzzy"
    assert shallow_hit[3] == "shallow elevator"
    assert lookup_research_cache(shallow_db, SPACE_ELEVATOR_KEY_2, "english", 30, 40, 8, embedding_percent=40, mode="deep") is None

    deep_db = str(tmp_path / "fuzzy_deep.db")
    _web_cache_set(deep_db, "research", deep_key, "deep elevator", 50 * 1024 * 1024)
    deep_hit = lookup_research_cache(deep_db, SPACE_ELEVATOR_KEY_2, "english", 30, 40, 8, embedding_percent=40, mode="deep")
    assert deep_hit is not None
    assert deep_hit[0] == "hit_fuzzy"
    assert deep_hit[1] == deep_key
    assert deep_hit[3] == "deep elevator"
    assert lookup_research_cache(deep_db, SPACE_ELEVATOR_KEY_2, "english", 30, 40, 8, embedding_percent=40) is None

    embed_db = str(tmp_path / "embed.db")
    pizza_shallow = "english|best nearby pizza"
    pizza_deep = "deep|english|best nearby pizza"
    _web_cache_set(embed_db, "research", pizza_shallow, "shallow pizza", 50 * 1024 * 1024)
    _web_cache_set(embed_db, "research", pizza_deep, "deep pizza", 50 * 1024 * 1024)
    # Shallow vector is a closer match. A mode-blind search would return it for both lookups.
    store_research_cache_embeddings(
        embed_db,
        [
            (pizza_shallow, "best nearby pizza", [1.0, 0.0]),
            (pizza_deep, "best nearby pizza", [0.9, 0.1]),
        ],
        embedding_model="test-model",
    )
    with patch("plugin.chatbot.web_research_cache._research_cache_embedding_configured", return_value=True), \
         patch("plugin.chatbot.web_research_cache._get_embedding_model_or_none", return_value="test-model"), \
         patch(
             "plugin.embeddings.embedding_client.embed_texts",
             return_value=EmbeddingBatch(model="test-model", dim=2, vectors=[[1.0, 0.0]], indices=[0]),
         ):
        shallow_embed = lookup_research_cache(
            embed_db, "good pizza around", "english", 30, 90, 8, embedding_percent=90, ctx=object(), embedding_text="pizza around good",
        )
        deep_embed = lookup_research_cache(
            embed_db, "good pizza around", "english", 30, 90, 8, embedding_percent=90, ctx=object(), embedding_text="pizza around good", mode="deep",
        )
    assert shallow_embed is not None
    assert shallow_embed[0] == "hit_embedding"
    assert shallow_embed[1] == pizza_shallow
    assert shallow_embed[3] == "shallow pizza"
    assert deep_embed is not None
    assert deep_embed[0] == "hit_embedding"
    assert deep_embed[1] == pizza_deep
    assert deep_embed[3] == "deep pizza"


def test_research_cache_similarity_beats_union_jaccard_for_longer_repeat_query():
    a = stem_set_from_word_key(SPACE_ELEVATOR_KEY_1, "english")
    b = stem_set_from_word_key(SPACE_ELEVATOR_KEY_2, "english")
    assert a and b
    assert len(a & b) / len(a | b) < 0.40
    assert research_cache_similarity(a, b) >= 0.40


def test_get_research_fluff_words_includes_gettext_tokens(monkeypatch):
    from plugin.chatbot.web_research_cache import clear_research_fluff_words_cache, get_research_fluff_words

    def mock_(message: str) -> str:
        return {"research": "recherche", "compile": "compiler"}.get(message, message)

    clear_research_fluff_words_cache()
    monkeypatch.setattr("plugin.framework.i18n._", mock_)
    monkeypatch.setattr("plugin.chatbot.research_cache_fluff._", mock_)
    fluff = get_research_fluff_words(snowball_lang="french")
    assert "recherche" in fluff
    assert "compiler" in fluff


def test_get_research_fluff_words_cached_per_locale(monkeypatch):
    from plugin.chatbot import web_research_cache as wrc
    from plugin.chatbot.web_research_cache import clear_research_fluff_words_cache

    calls: list[int] = []

    def counting_fluff() -> tuple[str, ...]:
        calls.append(1)
        return ("research",)

    clear_research_fluff_words_cache()
    monkeypatch.setattr("plugin.chatbot.research_cache_fluff.translated_research_cache_fluff", counting_fluff)
    first = wrc.get_research_fluff_words(snowball_lang="english")
    second = wrc.get_research_fluff_words(snowball_lang="english")
    assert first is second
    assert len(calls) == 1
    other = wrc.get_research_fluff_words(snowball_lang="french")
    assert other is not first
    assert len(calls) == 2


def test_lookup_bare_key_is_english_only(tmp_path):
    from plugin.contrib.smolagents.default_tools import _web_cache_set

    db_file = str(tmp_path / "writeragent_web_cache.db")
    _web_cache_set(db_file, "research", "paris restaurants", "english legacy", 50 * 1024 * 1024)
    _web_cache_set(db_file, "research", "french|paris restaurants", "french row", 50 * 1024 * 1024)

    french = lookup_research_cache(
        db_file, "paris restaurants", "french", max_age_days=30, jaccard_percent=100, min_overlap=99, embedding_percent=100,
    )
    english = lookup_research_cache(
        db_file, "paris restaurants", "english", max_age_days=30, jaccard_percent=100, min_overlap=99, embedding_percent=100,
    )
    assert french is not None and french[3] == "french row"
    assert english is not None and english[3] == "english legacy"


def test_store_embeddings_skips_row_whose_parent_was_evicted(tmp_path):
    import sqlite3

    db_file = str(tmp_path / "writeragent_web_cache.db")
    store_research_cache_embeddings(
        db_file,
        [("english|gone", "gone", [1.0, 0.0])],
        embedding_model="test-model",
    )
    conn = sqlite3.connect(db_file)
    try:
        count = conn.execute("SELECT COUNT(*) FROM web_cache_embeddings").fetchone()[0]
    finally:
        conn.close()
    assert count == 0


def test_resolve_research_locale_reraises_disposed_document():
    from plugin.framework.errors import DocumentDisposedError

    class RuntimeException(Exception):
        pass

    doc = MagicMock()
    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=False),
        patch("plugin.framework.queue_executor.main.call", side_effect=DisposedException("gone")),
    ):
        with pytest.raises(DisposedException):
            resolve_research_locale(None, doc)

    # Thread-guard teardown raises DocumentDisposedError. That name does not
    # contain DisposedException, so a name-only check would swallow it and
    # cache the run as english.
    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=False),
        patch("plugin.framework.queue_executor.main.call", side_effect=DocumentDisposedError("gone")),
    ):
        with pytest.raises(DocumentDisposedError):
            resolve_research_locale(None, doc)

    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=False),
        patch("plugin.framework.queue_executor.main.call", side_effect=RuntimeException("uno")),
    ):
        assert resolve_research_locale(None, doc) == ("en_US", "english")

    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=False),
        patch("plugin.framework.queue_executor.main.call", side_effect=[AttributeError("CharLocale"), "fr_FR"]),
    ):
        assert resolve_research_locale(None, doc) == ("fr_FR", "french")


def test_lookup_research_cache_fuzzy_hit(tmp_path):
    from plugin.contrib.smolagents.default_tools import _web_cache_set

    db_file = str(tmp_path / "writeragent_web_cache.db")
    _web_cache_set(db_file, "research", SPACE_ELEVATOR_KEY_1, "Cached elevator report", 50 * 1024 * 1024)

    hit = lookup_research_cache(
        db_file,
        SPACE_ELEVATOR_KEY_2,
        "english",
        max_age_days=30,
        jaccard_percent=40,
        min_overlap=8,
        embedding_percent=40,
    )
    assert hit is not None
    event, matched_raw_key, score, cached = hit
    assert event == "hit_fuzzy"
    assert matched_raw_key == SPACE_ELEVATOR_KEY_1
    assert score >= 0.40
    assert cached == "Cached elevator report"


def test_web_cache_schema_adds_embeddings_table_to_existing_db(tmp_path):
    import sqlite3
    from plugin.contrib.smolagents.default_tools import _web_cache_get

    db_file = str(tmp_path / "writeragent_web_cache.db")
    conn = sqlite3.connect(db_file)
    try:
        conn.execute(
            "CREATE TABLE web_cache "
            "(kind TEXT, key TEXT, value TEXT, size INTEGER, created_at REAL, PRIMARY KEY (kind, key))"
        )
        conn.commit()
    finally:
        conn.close()

    assert _web_cache_get(db_file, "research", "missing", max_age_days=30) is None

    conn = sqlite3.connect(db_file)
    try:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'web_cache_embeddings'"
        ).fetchone()
        columns = {col[1] for col in conn.execute("PRAGMA table_info(web_cache_embeddings)").fetchall()}
    finally:
        conn.close()
    assert row == ("web_cache_embeddings",)
    assert "embedding_text" in columns


def test_lookup_research_cache_embedding_hit(tmp_path):
    from plugin.contrib.smolagents.default_tools import _web_cache_set

    db_file = str(tmp_path / "writeragent_web_cache.db")
    raw_key = "english|best nearby pizza"
    _web_cache_set(db_file, "research", raw_key, "Cached pizza report", 50 * 1024 * 1024)
    _web_cache_set(db_file, "research", "english|space elevator physics", "Cached space report", 50 * 1024 * 1024)
    store_research_cache_embeddings(
        db_file,
        [
            (raw_key, "best nearby pizza", [1.0, 0.0]),
            ("english|space elevator physics", "space elevator physics", [0.0, 1.0]),
        ],
        embedding_model="test-model",
    )

    with patch("plugin.chatbot.web_research_cache._research_cache_embedding_configured", return_value=True), \
         patch("plugin.chatbot.web_research_cache._get_embedding_model_or_none", return_value="test-model"), \
         patch(
             "plugin.embeddings.embedding_client.embed_texts",
             return_value=EmbeddingBatch(model="test-model", dim=2, vectors=[[1.0, 0.0]], indices=[0]),
         ) as embed_texts:
        hit = lookup_research_cache(
            db_file,
            "good pizza around",
            "english",
            max_age_days=30,
            jaccard_percent=60,
            min_overlap=8,
            embedding_percent=60,
            ctx=object(),
            embedding_text="pizza around good",
        )

    embed_texts.assert_called_once()
    assert embed_texts.call_args.args[1] == ["pizza around good"]
    # Must not override with a short lookup timeout; embed_texts default uses the long trusted budget.
    assert embed_texts.call_args.kwargs.get("timeout_sec") is None
    assert hit is not None
    event, matched_raw_key, score, cached = hit
    assert event == "hit_embedding"
    assert matched_raw_key == raw_key
    assert score == pytest.approx(1.0)
    assert cached == "Cached pizza report"


def test_lookup_research_cache_embedding_model_mismatch_falls_back_to_jaccard(tmp_path):
    from plugin.contrib.smolagents.default_tools import _web_cache_set

    db_file = str(tmp_path / "writeragent_web_cache.db")
    _web_cache_set(db_file, "research", SPACE_ELEVATOR_KEY_1, "Cached elevator report", 50 * 1024 * 1024)
    store_research_cache_embeddings(
        db_file,
        [(SPACE_ELEVATOR_KEY_1, SPACE_ELEVATOR_KEY_1, [1.0, 0.0])],
        embedding_model="old-model",
    )

    with patch("plugin.chatbot.web_research_cache._research_cache_embedding_configured", return_value=True), \
         patch("plugin.chatbot.web_research_cache._get_embedding_model_or_none", return_value="new-model"), \
         patch("plugin.embeddings.embedding_client.embed_texts") as embed_texts:
        hit = lookup_research_cache(
            db_file,
            SPACE_ELEVATOR_KEY_2,
            "english",
            max_age_days=30,
            jaccard_percent=40,
            min_overlap=8,
            embedding_percent=40,
            ctx=object(),
        )

    embed_texts.assert_not_called()
    assert hit is not None
    assert hit[0] == "hit_fuzzy"
    assert hit[3] == "Cached elevator report"


def test_research_cache_embedding_backfill_worker_stores_missing_vectors(tmp_path):
    from plugin.contrib.smolagents.default_tools import _web_cache_set

    db_file = str(tmp_path / "writeragent_web_cache.db")
    _web_cache_set(db_file, "research", "english|best nearby pizza", "Cached pizza report", 50 * 1024 * 1024)
    _web_cache_set(db_file, "research", "english|space elevator physics", "Cached space report", 50 * 1024 * 1024)

    def fake_embed_texts(ctx, texts, *, model=None, timeout_sec=None):
        del ctx, timeout_sec
        assert model == "test-model"
        vectors = [[1.0, 0.0] if "pizza" in text else [0.0, 1.0] for text in texts]
        return EmbeddingBatch(model="test-model", dim=2, vectors=vectors, indices=list(range(len(texts))))

    with patch("plugin.embeddings.embedding_client.embed_texts", side_effect=fake_embed_texts):
        _research_cache_embedding_backfill_worker(object(), db_file, 30, "test-model")

    with patch("plugin.chatbot.web_research_cache._research_cache_embedding_configured", return_value=True), \
         patch("plugin.chatbot.web_research_cache._get_embedding_model_or_none", return_value="test-model"), \
         patch(
             "plugin.embeddings.embedding_client.embed_texts",
             return_value=EmbeddingBatch(model="test-model", dim=2, vectors=[[0.0, 1.0]], indices=[0]),
         ):
        hit = lookup_research_cache(
            db_file,
            "orbital tether mechanics",
            "english",
            max_age_days=30,
            jaccard_percent=60,
            min_overlap=8,
            embedding_percent=60,
            ctx=object(),
        )

    assert hit is not None
    assert hit[0] == "hit_embedding"
    assert hit[1] == "english|space elevator physics"


def test_read_doc_char_locale_from_first_paragraph():
    char_locale = MagicMock(Language="fr", Country="FR")
    first_para = MagicMock()
    first_para.getPropertyValue.return_value = char_locale
    enum = MagicMock()
    enum.hasMoreElements.return_value = True
    enum.nextElement.return_value = first_para
    text = MagicMock()
    text.createEnumeration.return_value = enum
    doc = MagicMock()
    doc.getText.return_value = text

    assert _read_doc_char_locale(doc) == ("fr_FR", "french")


def test_read_doc_char_locale_empty_doc_returns_none():
    enum = MagicMock()
    enum.hasMoreElements.return_value = False
    text = MagicMock()
    text.createEnumeration.return_value = enum
    doc = MagicMock()
    doc.getText.return_value = text

    assert _read_doc_char_locale(doc) is None


def test_resolve_research_locale_uses_main_thread_for_doc():
    doc = MagicMock()
    calls: list[str] = []

    def fake_execute(fn, *args, **kwargs):
        calls.append("main")
        return fn()

    with patch("plugin.framework.queue_executor.main.call", side_effect=fake_execute), \
         patch("plugin.chatbot.web_research_cache._read_doc_char_locale", return_value=("de_DE", "german")) as read_doc:
        result_holder: list[tuple[str, str]] = []

        def worker():
            result_holder.append(resolve_research_locale(None, doc))

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join(timeout=5.0)
        assert not thread.is_alive()
        assert result_holder == [("de_DE", "german")]
        assert calls == ["main"]
        read_doc.assert_called_once_with(doc)


def test_resolve_research_locale_send_cancelled_falls_back():
    from plugin.framework.send_cancellation import SendCancelled

    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=False),
        patch("plugin.framework.queue_executor.main.call", side_effect=SendCancelled()),
    ):
        assert resolve_research_locale(None, MagicMock()) == ("en_US", "english")


@pytest.mark.parametrize(
    "snowball_lang, normalized",
    [("french", "chere"), ("spanish", "algun"), ("portuguese", "ate")],
)
def test_fluff_normalizes_accented_stop_words(snowball_lang, normalized):
    from plugin.chatbot.web_research_cache import get_research_fluff_words

    assert normalized in get_research_fluff_words(snowball_lang=snowball_lang)


def test_fluff_keeps_topical_words_after_normalization():
    from plugin.chatbot.web_research_cache import get_research_fluff_words

    fluff = get_research_fluff_words(snowball_lang="spanish")
    assert "restaurantes" not in fluff
    assert "madrid" not in fluff
    assert "historia" not in fluff


def test_get_stemmer_unknown_language_falls_back_to_english(monkeypatch):
    import types

    from plugin.chatbot import web_research_cache as wrc

    english = object()

    def _stemmer(lang: str):
        if lang == "english":
            return english
        raise KeyError(lang)

    monkeypatch.setitem(sys.modules, "snowballstemmer", types.SimpleNamespace(stemmer=_stemmer))
    monkeypatch.setattr(wrc, "_STEMMER_CACHE", {})
    assert wrc._get_stemmer("klingon") is english


def test_get_stemmer_holds_lock_during_cache_lookup_and_insert(monkeypatch):
    import types

    from plugin.chatbot import web_research_cache as wrc

    lock_states: list[bool] = []
    english = object()

    def _stemmer(lang: str):
        lock_states.append(wrc._STEMMER_LOCK.locked())
        return english

    monkeypatch.setitem(sys.modules, "snowballstemmer", types.SimpleNamespace(stemmer=_stemmer))
    monkeypatch.setattr(wrc, "_STEMMER_CACHE", {})
    assert wrc._get_stemmer("english") is english
    assert lock_states == [True]
    assert not wrc._STEMMER_LOCK.locked()


def test_resolve_research_locale_calc_doc_falls_back_to_ui_locale(caplog):
    import logging

    from plugin.framework.doc_type import CALC_DOCUMENT_SERVICE

    calc_doc = MagicMock(spec=["supportsService"])
    calc_doc.supportsService.side_effect = lambda svc: svc == CALC_DOCUMENT_SERVICE

    caplog.set_level(logging.DEBUG)
    with patch("plugin.framework.i18n.get_lo_locale", return_value="de_DE"):
        assert resolve_research_locale(object(), calc_doc) == ("de_DE", "german")
    assert "document language detection failed" not in caplog.text


def test_research_cache_embedding_backfill_worker_preserves_concurrent_row_and_repairs_stale_hash(tmp_path):
    import sqlite3

    from plugin.chatbot import web_research_cache as wrc
    from plugin.contrib.smolagents.default_tools import _web_cache_set

    db_file = str(tmp_path / "writeragent_web_cache.db")
    missing_key = "english|best nearby pizza"
    stale_key = "english|space elevator physics"
    _web_cache_set(db_file, "research", missing_key, "Cached pizza report", 50 * 1024 * 1024)
    _web_cache_set(db_file, "research", stale_key, "Cached space report", 50 * 1024 * 1024)
    # Seed a stale-hash row for stale_key (e.g. from an older key-parser version).
    store_research_cache_embeddings(
        db_file,
        [(stale_key, "old stale text", [0.1, 0.9])],
        embedding_model="test-model",
    )
    conn = sqlite3.connect(db_file)
    try:
        conn.execute(
            "UPDATE web_cache_embeddings SET embedding_text = NULL, text_hash = ? WHERE key = ?",
            ("stale-hash", stale_key),
        )
        conn.commit()
    finally:
        conn.close()

    embed_calls = 0

    def fake_embed(ctx, texts, *, model):
        nonlocal embed_calls
        embed_calls += 1
        # Simulate the concurrent row worker writing order-preserving text while backfill embeds.
        if embed_calls == 1:
            store_research_cache_embeddings(
                db_file,
                [(missing_key, "pizza nearby best", [1.0, 0.0])],
                embedding_model=model,
            )
        return EmbeddingBatch(
            model=model,
            dim=2,
            vectors=[[0.0, 1.0] for _idx in texts],
            indices=list(range(len(texts))),
        )

    wrc._EMBEDDING_BACKFILL_IN_FLIGHT.add((db_file, "test-model"))
    with patch("plugin.embeddings.embedding_client.embed_texts", side_effect=fake_embed):
        wrc._research_cache_embedding_backfill_worker(object(), db_file, 30, "test-model")

    assert embed_calls == 1
    assert (db_file, "test-model") not in wrc._EMBEDDING_BACKFILL_IN_FLIGHT

    conn = sqlite3.connect(db_file)
    try:
        rows = {
            k: (txt, h)
            for k, txt, h in conn.execute(
                "SELECT key, embedding_text, text_hash FROM web_cache_embeddings WHERE embedding_model = ?",
                ("test-model",),
            ).fetchall()
        }
    finally:
        conn.close()
    assert rows[missing_key][0] == "pizza nearby best"
    assert rows[stale_key][0] == "space elevator physics"
    assert rows[stale_key][1] == wrc._embedding_text_hash("space elevator physics")
