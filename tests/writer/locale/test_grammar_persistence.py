# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
import json
import shutil
import tempfile
import threading
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from plugin.writer.locale.grammar_persistence import GRAMMAR_CACHE_VERSION, GRAMMAR_DOC_CACHE_UDPROP

_TEST_IDENT = "llm:test"


def _v3_payload(*, good: list | None = None, bad: dict | None = None) -> dict:
    """Locale-blind blob. Version stays 3 even after the writer moved to v4."""
    return {
        "version": 3,
        "model": _TEST_IDENT,
        "good": good or [],
        "bad": bad or {},
        "ignored_rules": [],
    }

class TestGrammarPersistence:
    def setup_method(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.ctx = MagicMock()

    def teardown_method(self):
        shutil.rmtree(self.tmp_dir)

    def test_get_persistence_document_mode_per_doc_id(self) -> None:
        from plugin.writer.locale import grammar_persistence as gp

        gp.grammar_registry.doc_persistence_instances.clear()
        try:
            pa = gp.get_persistence("runtime-a")
            pb = gp.get_persistence("runtime-b")
            pa2 = gp.get_persistence("runtime-a")
            assert pa is not None
            assert pa is pa2
            assert pa is not pb
        finally:
            gp.grammar_registry.clear_all()

    def test_get_persistence_doc_id_alone_decides(self) -> None:
        """doc_id alone decides whether a per-document cache exists, with no UNO context required."""
        from plugin.writer.locale import grammar_persistence as gp

        gp.grammar_registry.doc_persistence_instances.clear()
        try:
            assert gp.get_persistence("") is None
            assert gp.get_persistence(None) is None
            p1 = gp.get_persistence("doc-no-ctx")
            assert isinstance(p1, gp.DocumentPersistence)
            p2 = gp.get_persistence("doc-no-ctx")
            assert p2 is p1
        finally:
            gp.grammar_registry.clear_all()

    def test_get_persistence_with_model_reuses_instance(self) -> None:
        """First get_persistence(..., model=) binds; later calls return the same instance."""
        from plugin.writer.locale import grammar_persistence as gp

        model = MagicMock()
        gp.grammar_registry.doc_persistence_instances.clear()
        try:
            pa = gp.get_persistence("2", model=model)
            pb = gp.get_persistence("2")
            assert pa is not None
            assert pa is pb
            assert pa.model is model
        finally:
            gp.grammar_registry.clear_all()

    def test_proofreading_doc_id_resolves_via_registered_active_model(self) -> None:
        """LO passes linguistic ids like '2', not RuntimeUID — cache must load via model= binding."""
        from plugin.writer.locale import grammar_persistence as gp
        from plugin.writer.locale.grammar_persistence import DocumentPersistence

        model = MagicMock()
        cached = _v3_payload(
            bad={"fp_cached": [{"s": 0, "l": 3, "g": ["fix"], "c": "c", "f": "f", "r": "wa_g_rule||test"}]},
        )
        gp.grammar_registry.doc_persistence_instances.clear()
        try:
            with patch("plugin.writer.locale.grammar_settings.checker_identity", return_value=_TEST_IDENT), \
                 patch("plugin.doc.udprops.get_document_property", return_value=json.dumps(cached)):
                dp = DocumentPersistence("2", model=model)
                hit = dp.get("fp_cached", "")
            assert hit is not None
            assert len(hit) == 1
            assert dp.model is model
        finally:
            gp.grammar_registry.clear_all()

    def test_lazy_bind_loads_udprops_after_init_without_model(self) -> None:
        """Cache embedded in the ODT must load once get_persistence(..., model=) binds the doc."""
        from plugin.writer.locale import grammar_persistence as gp

        model = MagicMock()
        cached = _v3_payload(
            bad={"fp_cached": [{"s": 0, "l": 3, "g": ["fix"], "c": "c", "f": "f", "r": "wa_g_rule||test"}]},
        )
        gp.grammar_registry.doc_persistence_instances.clear()
        try:
            with patch("plugin.writer.locale.grammar_settings.checker_identity", return_value=_TEST_IDENT), \
                 patch("plugin.doc.udprops.get_document_property", return_value=json.dumps(cached)):
                dp = gp.DocumentPersistence("2")
                gp.grammar_registry.doc_persistence_instances["2"] = dp
                assert dp.model is None
                gp.get_persistence("2", model=model)
                hit = dp.get("fp_cached", "")

            assert hit is not None
            assert len(hit) == 1
            assert hit[0]["n_error_start"] == 0
            assert dp.model is model
        finally:
            gp.grammar_registry.clear_all()

    def test_document_persistence_persist_prunes_to_session(self) -> None:
        from plugin.writer.locale.grammar_persistence import DocumentPersistence

        model = MagicMock()
        with patch("plugin.doc.udprops.get_document_property", return_value=None):
            dp = DocumentPersistence("doc-x", model=model)
        assert dp.get("fp_missing", "en-US") is None
        dp.put("fp1", "en-US", [{"n_error_start": 0, "n_error_length": 1}])
        dp.put("fp2", "en-US", [])
        dp.get("fp1", "en-US")
        with patch("plugin.doc.udprops.set_document_property") as mock_set:
            dp._persist_to_udprops()
        assert mock_set.called
        args = mock_set.call_args[0]
        assert args[0] is model
        written = json.loads(str(args[2]))
        assert written.get("version") == GRAMMAR_CACHE_VERSION
        assert "model" in written
        en = written["locales"]["en-US"]
        assert "fp1" in en.get("bad", {})
        assert "fp2" in en.get("good", [])
        assert en["bad"]["fp1"][0]["s"] == 0

    def _save(self, identity: str, *, cached: dict | None = None, ignore: str | None = None) -> dict[str, str]:
        """Check two sentences as *identity*, save, and return the document's properties."""
        from plugin.writer.locale.grammar_persistence import DocumentPersistence

        props: dict[str, str] = {}
        if cached is not None:
            props[GRAMMAR_DOC_CACHE_UDPROP] = json.dumps(cached)
        with patch("plugin.writer.locale.grammar_settings.checker_identity", return_value=identity), \
             patch("plugin.doc.udprops.get_document_property", side_effect=lambda _m, name, default=None: props.get(name, default)), \
             patch("plugin.doc.udprops.set_document_property", side_effect=lambda _m, name, value: props.__setitem__(name, value)), \
             patch("plugin.doc.udprops.remove_document_property", side_effect=lambda _m, name: props.pop(name, None)):
            dp = DocumentPersistence("doc-save", model=MagicMock())
            dp.ensure_identity(identity)
            dp.put("fp_bad", "en-US", [{"n_error_start": 0, "n_error_length": 1, "suggestions": ["secret"]}])
            dp.put("fp_good", "en-US", [])
            if ignore is not None:
                dp.add_ignored_rule(ignore)
            dp._persist_to_udprops()
        return props

    def test_harper_save_leaves_no_property(self) -> None:
        """Harper results must not travel with the file when no rule is ignored."""
        assert self._save("harper") == {}

    def test_harper_save_removes_rows_of_an_earlier_save(self) -> None:
        """Saving again cleans a document that already carries Harper rows."""
        old = {
            "version": 4,
            "model": "harper",
            "locales": {"en-US": {"good": ["fp_old"], "bad": {"fp_old_bad": [{"s": 0, "l": 1, "g": ["old"]}]}}},
            "ignored_rules": [],
        }
        assert self._save("harper", cached=old) == {}

    def test_harper_save_keeps_only_ignored_rules(self) -> None:
        """The user's ignored rules stay with the document, the sentence rows do not."""
        written = json.loads(self._save("harper", ignore="harper||AnA")[GRAMMAR_DOC_CACHE_UDPROP])
        assert written["ignored_rules"] == ["harper||AnA"]
        assert written["locales"] == {}

    @pytest.mark.parametrize("identity", [_TEST_IDENT, "languagetool", "vale"])
    def test_other_checkers_still_save_rows(self, identity: str) -> None:
        written = json.loads(self._save(identity)[GRAMMAR_DOC_CACHE_UDPROP])
        assert set(written["locales"]["en-US"]["bad"]) == {"fp_bad"}
        assert written["locales"]["en-US"]["good"] == ["fp_good"]

    @pytest.mark.parametrize("event_name", ["OnSave", "OnSaveTo", "OnCopyTo"])
    def test_document_event_save_triggers_persist(self, event_name: str) -> None:
        """documentEventOccured save/copy events write cache without dirtying a clean document."""
        from plugin.writer.locale import grammar_persistence as gp

        model = MagicMock()
        model.isModified.return_value = False
        with patch("plugin.doc.udprops.get_document_property", return_value=None):
            dp = gp.DocumentPersistence(f"doc-{event_name}", model=model)

        dp.put("fp_save", "en-US", [])
        listener = gp._GrammarDocumentEventListener(dp)
        event = MagicMock()
        event.EventName = event_name

        with patch("plugin.doc.udprops.set_document_property") as mock_set:
            listener.documentEventOccured(event)

        assert mock_set.called, f"{event_name} must call set_document_property"
        args = mock_set.call_args[0]
        assert args[0] is model
        written = json.loads(str(args[2]))
        assert "fp_save" in written["locales"]["en-US"].get("good", [])
        model.setModified.assert_called_once_with(False)

    def test_add_ignored_rule_marks_document_dirty(self) -> None:
        """Explicit user rule edits still allow udprop writes to mark a clean document modified."""
        from plugin.writer.locale import grammar_persistence as gp

        model = MagicMock()
        model.isModified.return_value = False
        with patch("plugin.doc.udprops.get_document_property", return_value=None):
            dp = gp.DocumentPersistence("doc-ignore-dirty", model=model)

        with patch("plugin.doc.udprops.set_document_property") as mock_set:
            dp.add_ignored_rule("passive voice")

        assert mock_set.called
        model.setModified.assert_not_called()

    def test_document_event_on_unload_triggers_teardown(self) -> None:
        """documentEventOccured with OnUnload should teardown and clear the cache."""
        from plugin.writer.locale import grammar_persistence as gp

        model = MagicMock()
        with patch("plugin.doc.udprops.get_document_property", return_value=None):
            dp = gp.DocumentPersistence("doc-unload", model=model)

        dp.put("fp_x", "en-US", [])
        assert dp.get("fp_x", "en-US") is not None

        listener = gp._GrammarDocumentEventListener(dp)
        unload_event = MagicMock()
        unload_event.EventName = "OnUnload"
        listener.documentEventOccured(unload_event)

        assert dp._teardown_done
        assert dp.get("fp_x", "en-US") is None

    def test_document_event_on_unload_clears_locales_cache(self) -> None:
        """teardown must clear the document from doc_locales."""
        from plugin.writer.locale import grammar_persistence as gp

        model = MagicMock()
        with patch("plugin.doc.udprops.get_document_property", return_value=None):
            dp = gp.DocumentPersistence("doc-locales", model=model)

        gp.grammar_registry.record_enqueued_locale("doc-locales", "en-US")
        gp.grammar_registry.doc_persistence_instances["doc-locales"] = dp

        listener = gp._GrammarDocumentEventListener(dp)
        unload_event = MagicMock()
        unload_event.EventName = "OnUnload"
        listener.documentEventOccured(unload_event)

        assert dp._teardown_done
        assert "doc-locales" not in gp.grammar_registry.doc_locales

    def test_document_event_listener_disposing_triggers_teardown(self) -> None:
        """The single combined listener also handles broadcaster ``disposing``."""
        from plugin.writer.locale import grammar_persistence as gp

        model = MagicMock()
        with patch("plugin.doc.udprops.get_document_property", return_value=None):
            dp = gp.DocumentPersistence("doc-disp", model=model)

        listener = gp._GrammarDocumentEventListener(dp)
        listener.disposing(MagicMock())
        assert dp._teardown_done

    def test_document_persistence_entries_independent_of_sentence_cache(self) -> None:
        """DocumentPersistence._entries stores loaded/persisted data without touching grammar_registry.sentence_cache."""
        from plugin.writer.locale import grammar_persistence as gp

        model = MagicMock()
        cached = _v3_payload(
            good=["fp_clean"],
            bad={"fp_err": [{"s": 0, "l": 4, "g": ["test"], "c": "c", "f": "f", "r": "wa_g_rule||test"}]},
        )
        gp.grammar_registry.clear_all()
        try:
            with patch("plugin.writer.locale.grammar_settings.checker_identity", return_value=_TEST_IDENT), \
                 patch("plugin.doc.udprops.get_document_property", return_value=json.dumps(cached)):
                dp = gp.DocumentPersistence("doc-entries-test", model=model)

            # Check that _entries was populated
            assert len(dp._entries) == 2
            assert dp._entries["fp_clean"] == {"": []}
            assert len(dp._entries["fp_err"][""]) == 1

            # Check that grammar_registry.sentence_cache was NOT populated by _load_from_udprops
            assert len(gp.grammar_registry.sentence_cache) == 0

            # Check that get() returns from _entries and doesn't pollute sentence_cache
            hit_clean = dp.get("fp_clean", "")
            assert hit_clean == []
            hit_err = dp.get("fp_err", "")
            assert hit_err is not None
            assert len(hit_err) == 1
            assert len(gp.grammar_registry.sentence_cache) == 0

            # Check put() updates _entries without touching sentence_cache
            dp.put("fp_new", "en-US", [{"n_error_start": 2, "n_error_length": 3}])
            assert "fp_new" in dp._entries
            assert len(gp.grammar_registry.sentence_cache) == 0
        finally:
            gp.grammar_registry.clear_all()

    def test_sniff_v2_cache_identity(self) -> None:
        from plugin.writer.locale.grammar_persistence import sniff_v2_cache_identity

        assert sniff_v2_cache_identity({"bad": {"fp": [{"r": "harper||SpellCheck"}]}}) == "harper"
        assert sniff_v2_cache_identity({"bad": {"fp": [{"r": "wa_g_rule||comma"}]}}) == "llm"
        assert sniff_v2_cache_identity({"good": ["fp"], "bad": {}}) is None
        assert (sniff_v2_cache_identity(
                {"bad": {"a": [{"r": "harper||X"}], "b": [{"r": "wa_g_rule||Y"}]}}
            )) is None

    def test_v2_llm_adopts_first_incoming_model(self) -> None:
        """v2 LLM rows keep serving after upgrade: first llm: identity owns them."""
        from plugin.writer.locale import grammar_persistence as gp

        model = MagicMock()
        cached = {
            "version": 2,
            "good": ["fp_clean"],
            "bad": {"fp_err": [{"s": 0, "l": 4, "g": ["x"], "c": "c", "f": "f", "r": "wa_g_rule||test"}]},
        }
        gp.grammar_registry.clear_all()
        try:
            with patch("plugin.doc.udprops.get_document_property", return_value=json.dumps(cached)):
                dp = gp.DocumentPersistence("doc-v2-llm", model=model)
            assert len(dp._entries) == 2
            assert dp.get("fp_err", "") is None
            dp.ensure_identity("llm:gpt-upgrade")
            hit = dp.get("fp_err", "")
            assert hit is not None
            assert len(hit) == 1
            assert dp._blob_identity == "llm:gpt-upgrade"
        finally:
            gp.grammar_registry.clear_all()

    def test_v2_good_only_dropped(self) -> None:
        from plugin.writer.locale import grammar_persistence as gp

        model = MagicMock()
        cached = {"version": 2, "good": ["fp_clean"], "bad": {}}
        gp.grammar_registry.clear_all()
        try:
            with patch("plugin.doc.udprops.get_document_property", return_value=json.dumps(cached)):
                dp = gp.DocumentPersistence("doc-v2-good", model=model)
            assert len(dp._entries) == 0
        finally:
            gp.grammar_registry.clear_all()

    def test_v3_model_mismatch_skips_entries_and_keeps_ignored_rules(self) -> None:
        from plugin.writer.locale import grammar_persistence as gp

        model = MagicMock()
        cached = _v3_payload(good=["fp_clean"])
        cached["model"] = "harper"
        cached["ignored_rules"] = ["old-harper-rule"]
        gp.grammar_registry.clear_all()
        try:
            with patch("plugin.writer.locale.grammar_settings.checker_identity", return_value=_TEST_IDENT), \
                 patch("plugin.doc.udprops.get_document_property", return_value=json.dumps(cached)):
                dp = gp.DocumentPersistence("doc-mismatch", model=model)
            assert len(dp._entries) == 0
            assert dp.ignored_rules_snapshot() == {"old-harper-rule"}
            dp.ensure_identity(_TEST_IDENT)
            assert dp.ignored_rules_snapshot() == {"old-harper-rule"}
            with patch("plugin.writer.locale.grammar_settings.checker_identity", return_value=_TEST_IDENT), \
                 patch("plugin.doc.udprops.set_document_property") as mock_set:
                dp._persist_to_udprops()
            written = json.loads(str(mock_set.call_args[0][2]))
            assert written["model"] == _TEST_IDENT
            assert written["ignored_rules"] == ["old-harper-rule"]
        finally:
            gp.grammar_registry.clear_all()

    def test_v3_legacy_row_adopts_first_locale_only(self) -> None:
        """A locale-blind v3 row is not served to a second CharLocale."""
        from plugin.writer.locale import grammar_persistence as gp

        model = MagicMock()
        cached = _v3_payload(
            bad={"fp_same": [{"s": 0, "l": 3, "g": ["fix"], "c": "c", "f": "f", "r": "wa_g_rule||en"}]},
        )
        gp.grammar_registry.clear_all()
        try:
            with patch("plugin.writer.locale.grammar_settings.checker_identity", return_value=_TEST_IDENT), \
                 patch("plugin.doc.udprops.get_document_property", return_value=json.dumps(cached)):
                dp = gp.DocumentPersistence("doc-legacy-locale", model=model)
            # A non-adopting probe must not bind the blind row to a locale.
            assert dp.get("fp_same", "en-US", adopt_legacy=False) is None
            en_hit = dp.get("fp_same", "en-US")
            fr_hit = dp.get("fp_same", "fr-FR")
            assert dp.get("fp_same", "en-US", adopt_legacy=False) is not None
            assert en_hit is not None
            assert en_hit[0]["rule_identifier"] == "wa_g_rule||en"
            assert fr_hit is None
        finally:
            gp.grammar_registry.clear_all()

    def test_v4_round_trip_keeps_locales_apart(self) -> None:
        from plugin.writer.locale import grammar_persistence as gp

        model = MagicMock()
        gp.grammar_registry.clear_all()
        try:
            with patch("plugin.writer.locale.grammar_settings.checker_identity", return_value=_TEST_IDENT), \
                 patch("plugin.doc.udprops.get_document_property", return_value=None):
                dp = gp.DocumentPersistence("doc-v4", model=model)
            dp.put("fp_same", "en-US", [{"n_error_start": 0, "n_error_length": 1, "rule_identifier": "en"}])
            dp.put("fp_same", "fr-FR", [])
            with patch("plugin.writer.locale.grammar_settings.checker_identity", return_value=_TEST_IDENT), \
                 patch("plugin.doc.udprops.set_document_property") as mock_set:
                dp._persist_to_udprops()
            raw = str(mock_set.call_args[0][2])
            written = json.loads(raw)
            assert written["version"] == GRAMMAR_CACHE_VERSION
            assert "fp_same" in written["locales"]["en-US"]["bad"]
            assert "fp_same" in written["locales"]["fr-FR"]["good"]
            with patch("plugin.writer.locale.grammar_settings.checker_identity", return_value=_TEST_IDENT), \
                 patch("plugin.doc.udprops.get_document_property", return_value=raw):
                dp2 = gp.DocumentPersistence("doc-v4-load", model=model)
            en_hit = dp2.get("fp_same", "en-US")
            fr_hit = dp2.get("fp_same", "fr-FR")
            assert en_hit is not None
            assert en_hit[0]["rule_identifier"] == "en"
            assert fr_hit == []
        finally:
            gp.grammar_registry.clear_all()

    def test_identity_switch_keeps_loaded_ignored_rules(self) -> None:
        """A checker switch drops cached sentence rows but keeps the document's ignore rules."""
        from plugin.writer.locale import grammar_persistence as gp

        model = MagicMock()
        matched = _v3_payload(good=["fp_clean"])
        matched["ignored_rules"] = ["old-rule"]
        gp.grammar_registry.clear_all()
        try:
            with patch("plugin.writer.locale.grammar_settings.checker_identity", return_value=_TEST_IDENT), \
                 patch("plugin.doc.udprops.get_document_property", return_value=json.dumps(matched)):
                dp = gp.DocumentPersistence("doc-ignore-switch", model=model)
            assert "old-rule" in dp.ignored_rules_snapshot()
            dp.ensure_identity(_TEST_IDENT)
            assert "old-rule" in dp.ignored_rules_snapshot()
            dp.ensure_identity("harper")
            assert dp.ignored_rules_snapshot() == {"old-rule"}
            assert dp._entries == {}
            with patch("plugin.writer.locale.grammar_settings.checker_identity", return_value="harper"), \
                 patch("plugin.doc.udprops.set_document_property") as mock_set:
                dp._persist_to_udprops()
            written = json.loads(str(mock_set.call_args[0][2]))
            assert written["model"] == "harper"
            assert written["ignored_rules"] == ["old-rule"]
        finally:
            gp.grammar_registry.clear_all()

    def test_v4_provider_switch_on_load_drops_sentences_keeps_ignored_rules_and_saves(self) -> None:
        """Loading a v4 blob from another provider drops sentence rows but keeps and re-saves ignore rules."""
        from plugin.writer.locale import grammar_persistence as gp

        model = MagicMock()
        cached = {
            "version": 4,
            "model": "harper",
            "locales": {"en-US": {"good": ["fp_clean"], "bad": {}}},
            "ignored_rules": ["harper-rule-1", "harper-rule-2"],
        }
        gp.grammar_registry.clear_all()
        try:
            with patch("plugin.writer.locale.grammar_settings.checker_identity", return_value="llm:gpt-4"), \
                 patch("plugin.doc.udprops.get_document_property", return_value=json.dumps(cached)):
                dp = gp.DocumentPersistence("doc-v4-switch", model=model)
            assert dp._entries == {}
            assert dp.ignored_rules_snapshot() == {"harper-rule-1", "harper-rule-2"}
            dp.ensure_identity("llm:gpt-4")
            with patch("plugin.writer.locale.grammar_settings.checker_identity", return_value="llm:gpt-4"), \
                 patch("plugin.doc.udprops.set_document_property") as mock_set:
                dp._persist_to_udprops()
            written = json.loads(str(mock_set.call_args[0][2]))
            assert written["model"] == "llm:gpt-4"
            assert set(written["ignored_rules"]) == {"harper-rule-1", "harper-rule-2"}
        finally:
            gp.grammar_registry.clear_all()

    def test_v2_good_only_keeps_ignored_rules_on_save(self) -> None:
        """A good-only v2 blob drops unclassifiable sentences but keeps and re-saves ignored_rules."""
        from plugin.writer.locale import grammar_persistence as gp

        model = MagicMock()
        cached = {
            "version": 2,
            "good": ["fp_clean"],
            "bad": {},
            "ignored_rules": ["LongSentences"],
        }
        gp.grammar_registry.clear_all()
        try:
            with patch("plugin.writer.locale.grammar_settings.checker_identity", return_value=_TEST_IDENT), \
                 patch("plugin.doc.udprops.get_document_property", return_value=json.dumps(cached)):
                dp = gp.DocumentPersistence("doc-v2-good-ignore", model=model)
            assert dp._entries == {}
            assert dp.ignored_rules_snapshot() == {"LongSentences"}
            dp.ensure_identity(_TEST_IDENT)
            with patch("plugin.writer.locale.grammar_settings.checker_identity", return_value=_TEST_IDENT), \
                 patch("plugin.doc.udprops.set_document_property") as mock_set:
                dp._persist_to_udprops()
            written = json.loads(str(mock_set.call_args[0][2]))
            assert written["ignored_rules"] == ["LongSentences"]
        finally:
            gp.grammar_registry.clear_all()

    def test_pre_bind_ignored_rule_unions_with_blob_on_save(self) -> None:
        """An ignore rule added before model bind unions with the blob's saved list."""
        from plugin.writer.locale import grammar_persistence as gp

        model = MagicMock()
        cached = _v3_payload(good=["fp_clean"])
        cached["model"] = "harper"
        cached["ignored_rules"] = ["blob-rule"]
        gp.grammar_registry.clear_all()
        try:
            dp = gp.get_persistence("doc-pre-bind")
            assert dp is not None
            with patch("plugin.writer.locale.grammar_settings.checker_identity", return_value=_TEST_IDENT):
                dp.add_ignored_rule("live-rule")
            with patch("plugin.writer.locale.grammar_settings.checker_identity", return_value=_TEST_IDENT), \
                 patch("plugin.doc.udprops.get_document_property", return_value=json.dumps(cached)):
                gp.get_persistence("doc-pre-bind", model=model)
            assert dp.ignored_rules_snapshot() == {"live-rule", "blob-rule"}
            dp.ensure_identity(_TEST_IDENT)
            with patch("plugin.writer.locale.grammar_settings.checker_identity", return_value=_TEST_IDENT), \
                 patch("plugin.doc.udprops.set_document_property") as mock_set:
                dp._persist_to_udprops()
            written = json.loads(str(mock_set.call_args[0][2]))
            assert set(written["ignored_rules"]) == {"live-rule", "blob-rule"}
        finally:
            gp.grammar_registry.clear_all()

    def test_apply_language_change_paragraph_relative(self) -> None:
        """Language change must update char locale via a paragraph-relative cursor offset."""
        from plugin.writer.locale import grammar_persistence as gp
        from plugin.writer.locale.grammar_worker import apply_language_change

        model = MagicMock()
        ctrl = MagicMock()
        view_cursor = MagicMock()
        view_start = MagicMock()
        text_obj = MagicMock()
        doc_cursor = MagicMock()

        gp.grammar_registry.doc_persistence_instances["test-doc"] = gp.DocumentPersistence("test-doc", model=model)
        model.getCurrentController.return_value = ctrl
        ctrl.getViewCursor.return_value = view_cursor
        view_cursor.getStart.return_value = view_start
        view_cursor.getText.return_value = text_obj
        text_obj.createTextCursorByRange.return_value = doc_cursor

        doc_cursor.gotoStartOfParagraph = MagicMock(return_value=True)
        doc_cursor.goRight = MagicMock(return_value=True)
        doc_cursor.getString.return_value = "Hola."

        # Test start_pos=5
        apply_language_change("test-doc", "Hola.", "es-ES", start_pos=5, paragraph_text="")

        model.getText.assert_not_called()
        text_obj.createTextCursorByRange.assert_called_once_with(view_start)
        doc_cursor.gotoStartOfParagraph.assert_called_once_with(False)
        assert doc_cursor.goRight.call_count == 2
        doc_cursor.goRight.assert_any_call(5, False)
        doc_cursor.goRight.assert_any_call(5, True)

        doc_cursor.setPropertyValue.assert_called_once()
        args, _ = doc_cursor.setPropertyValue.call_args
        assert args[0] == "CharLocale"
        # Language/Country are dynamically set on mock object so assert they were accessed correctly or verify the struct setup
        # The struct creation returns a mock, so we can verify properties weren't None.
        assert args[1] is not None

    def test_apply_language_change_zero_offset_is_paragraph_start(self) -> None:
        """start_pos 0 is the first sentence, not findNext from the caret."""
        from plugin.writer.locale import grammar_persistence as gp
        from plugin.writer.locale.grammar_worker import apply_language_change

        model = MagicMock()
        ctrl = MagicMock()
        view_cursor = MagicMock()
        view_start = MagicMock()
        text_obj = MagicMock()
        doc_cursor = MagicMock()

        gp.grammar_registry.doc_persistence_instances["test-doc-zero"] = gp.DocumentPersistence("test-doc-zero", model=model)
        try:
            model.getCurrentController.return_value = ctrl
            ctrl.getViewCursor.return_value = view_cursor
            view_cursor.getStart.return_value = view_start
            view_cursor.getText.return_value = text_obj
            text_obj.createTextCursorByRange.return_value = doc_cursor
            doc_cursor.gotoStartOfParagraph = MagicMock(return_value=True)
            doc_cursor.goRight = MagicMock(return_value=True)
            doc_cursor.getString.return_value = "Hola."

            apply_language_change("test-doc-zero", "Hola.", "es-ES", start_pos=0, paragraph_text="")

            text_obj.createTextCursorByRange.assert_called_once_with(view_start)
            doc_cursor.gotoStartOfParagraph.assert_called_once_with(False)
            doc_cursor.goRight.assert_called_once_with(5, True)
            doc_cursor.setPropertyValue.assert_called_once()
            assert doc_cursor.setPropertyValue.call_args.args[0] == "CharLocale"
            model.findNext.assert_not_called()
        finally:
            gp.grammar_registry.doc_persistence_instances.pop("test-doc-zero", None)

    def test_apply_language_change_zero_offset_skips_caret_search_on_mismatch(self) -> None:
        """A miss calls neither findFirst nor findNext and writes nothing."""
        from plugin.writer.locale import grammar_persistence as gp
        from plugin.writer.locale.grammar_worker import apply_language_change

        model = MagicMock()
        ctrl = MagicMock()
        view_cursor = MagicMock()
        view_start = MagicMock(name="view_start")
        text_obj = MagicMock()
        doc_cursor = MagicMock()

        gp.grammar_registry.doc_persistence_instances["test-doc-miss"] = gp.DocumentPersistence("test-doc-miss", model=model)
        try:
            model.getCurrentController.return_value = ctrl
            ctrl.getViewCursor.return_value = view_cursor
            view_cursor.getStart.return_value = view_start
            view_cursor.getText.return_value = text_obj
            text_obj.createTextCursorByRange.return_value = doc_cursor
            doc_cursor.gotoStartOfParagraph = MagicMock(return_value=True)
            doc_cursor.goRight = MagicMock(return_value=True)
            doc_cursor.getString.return_value = "Other."
            model.findAll.return_value = None

            res = apply_language_change("test-doc-miss", "Hola.", "es-ES", start_pos=0, paragraph_text="")

            assert res is False
            model.findNext.assert_not_called()
            model.findFirst.assert_not_called()
            doc_cursor.setPropertyValue.assert_not_called()
        finally:
            gp.grammar_registry.doc_persistence_instances.pop("test-doc-miss", None)

    def test_apply_language_change_two_findall_hits_same_paragraph_writes_nothing(self) -> None:
        """Two findAll hits with the same paragraph text write nothing and return False."""
        from plugin.writer.locale import grammar_persistence as gp
        from plugin.writer.locale.grammar_worker import apply_language_change

        model = MagicMock()
        ctrl = MagicMock()
        view_cursor = MagicMock()
        text_obj = MagicMock()
        doc_cursor = MagicMock()

        gp.grammar_registry.doc_persistence_instances["test-doc-ambig"] = gp.DocumentPersistence("test-doc-ambig", model=model)
        try:
            model.getCurrentController.return_value = ctrl
            ctrl.getViewCursor.return_value = view_cursor
            view_cursor.getText.return_value = text_obj
            text_obj.createTextCursorByRange.return_value = doc_cursor
            doc_cursor.gotoStartOfParagraph = MagicMock(return_value=True)
            doc_cursor.goRight = MagicMock(return_value=True)
            doc_cursor.getString.return_value = "Mismatched."

            hit1 = MagicMock()
            hit2 = MagicMock()
            hit1.getText.return_value = text_obj
            hit2.getText.return_value = text_obj
            matches = MagicMock()
            matches.getCount.return_value = 2
            matches.getByIndex.side_effect = [hit1, hit2]
            model.findAll.return_value = matches

            para_cursor = MagicMock()
            para_cursor.getString.return_value = "Target paragraph."
            text_obj.createTextCursorByRange.side_effect = [doc_cursor, para_cursor, para_cursor]

            res = apply_language_change("test-doc-ambig", "Sentence.", "es-ES", start_pos=0, paragraph_text="Target paragraph.")
            assert res is False
            hit1.setPropertyValue.assert_not_called()
            hit2.setPropertyValue.assert_not_called()
        finally:
            gp.grammar_registry.doc_persistence_instances.pop("test-doc-ambig", None)

    def test_apply_language_change_one_findall_hit_matching_paragraph_writes_range(self) -> None:
        """One findAll hit whose paragraph equals paragraph_text writes that range."""
        from plugin.writer.locale import grammar_persistence as gp
        from plugin.writer.locale.grammar_worker import apply_language_change

        model = MagicMock()
        ctrl = MagicMock()
        view_cursor = MagicMock()
        text_obj = MagicMock()
        doc_cursor = MagicMock()

        gp.grammar_registry.doc_persistence_instances["test-doc-one"] = gp.DocumentPersistence("test-doc-one", model=model)
        try:
            model.getCurrentController.return_value = ctrl
            ctrl.getViewCursor.return_value = view_cursor
            view_cursor.getText.return_value = text_obj
            text_obj.createTextCursorByRange.return_value = doc_cursor
            doc_cursor.gotoStartOfParagraph = MagicMock(return_value=True)
            doc_cursor.goRight = MagicMock(return_value=True)
            doc_cursor.getString.return_value = "Mismatched."

            hit1 = MagicMock()
            hit2 = MagicMock()
            hit1.getText.return_value = text_obj
            hit2.getText.return_value = text_obj
            matches = MagicMock()
            matches.getCount.return_value = 2
            matches.getByIndex.side_effect = [hit1, hit2]
            model.findAll.return_value = matches

            tc1 = MagicMock()
            tc1.getString.return_value = "Target paragraph."
            tc2 = MagicMock()
            tc2.getString.return_value = "Other paragraph."

            text_obj.createTextCursorByRange.side_effect = [doc_cursor, tc1, tc2]

            res = apply_language_change("test-doc-one", "Sentence.", "es-ES", start_pos=0, paragraph_text="Target paragraph.")
            assert res is True
            hit1.setPropertyValue.assert_called_once()
            assert hit1.setPropertyValue.call_args[0][0] == "CharLocale"
            hit2.setPropertyValue.assert_not_called()
        finally:
            gp.grammar_registry.doc_persistence_instances.pop("test-doc-one", None)

    def test_second_bind_does_not_replace_model_or_reload(self) -> None:
        """A later model= must not swap the Writer or read udprops over live edits."""
        from plugin.writer.locale import grammar_persistence as gp

        first = MagicMock()
        second = MagicMock()
        gp.grammar_registry.clear_all()
        try:
            with patch("plugin.doc.udprops.get_document_property", return_value=None) as mock_get:
                dp = gp.get_persistence("2", model=first)
                assert dp is not None
                assert dp.model is first
                loads = mock_get.call_count
                again = gp.get_persistence("2", model=second)
                assert again is dp
                assert dp.model is first
                assert mock_get.call_count == loads
        finally:
            gp.grammar_registry.clear_all()

    def test_unknown_cache_version_clears(self) -> None:
        from plugin.writer.locale import grammar_persistence as gp

        model = MagicMock()
        future = {
            "version": 99,
            "model": _TEST_IDENT,
            "locales": {"en-US": {"good": ["fp_future"], "bad": {}}},
            "ignored_rules": ["future-rule"],
        }
        non_string_model = _v3_payload(good=["fp_clean"])
        non_string_model["model"] = ["not", "a", "string"]
        non_string_model["ignored_rules"] = ["bad-model-rule"]
        gp.grammar_registry.clear_all()
        try:
            with patch("plugin.writer.locale.grammar_settings.checker_identity", return_value=_TEST_IDENT), \
                 patch("plugin.doc.udprops.get_document_property", return_value=json.dumps(future)):
                dp = gp.DocumentPersistence("doc-future", model=model)
            assert dp._entries == {}
            assert dp._ignored_rules == set()
            with patch("plugin.writer.locale.grammar_settings.checker_identity", return_value=_TEST_IDENT), \
                 patch("plugin.doc.udprops.get_document_property", return_value=json.dumps(non_string_model)):
                dp_bad = gp.DocumentPersistence("doc-bad-model", model=model)
            assert dp_bad._entries == {}
            assert dp_bad.ignored_rules_snapshot() == {"bad-model-rule"}
        finally:
            gp.grammar_registry.clear_all()

    def test_concurrent_get_persistence_single_instance_and_listener(self) -> None:
        """Two threads calling get_persistence concurrently produce one instance and listener."""
        from plugin.writer.locale import grammar_persistence as gp

        model = MagicMock()
        listeners: list[object] = []
        model.addDocumentEventListener.side_effect = listeners.append
        barrier = threading.Barrier(2)

        orig_load = gp.DocumentPersistence._load_from_udprops

        def _slow_load(self_dp: Any) -> None:
            # Only one thread loads; the other blocks on _load_done, so this barrier never fills;
            # the timeout is the hold that keeps the race window open.
            try:
                barrier.wait(timeout=0.2)
            except threading.BrokenBarrierError:
                pass
            orig_load(self_dp)  # pyright: ignore[reportCallIssue,reportArgumentType]

        gp.grammar_registry.clear_all()
        try:
            results: list[object] = []

            def _thread_worker(with_model: bool) -> None:
                m = model if with_model else None
                dp = gp.get_persistence("doc-race", model=m)
                results.append(dp)

            with patch.object(gp.DocumentPersistence, "_load_from_udprops", _slow_load):
                t1 = threading.Thread(target=_thread_worker, args=(True,))
                t2 = threading.Thread(target=_thread_worker, args=(True,))
                t1.start()
                t2.start()
                t1.join(timeout=3.0)
                t2.join(timeout=3.0)

            assert len(gp.grammar_registry.doc_persistence_instances) == 1
            assert len(results) == 2
            assert results[0] is results[1]
            assert len(listeners) == 1
        finally:
            gp.grammar_registry.clear_all()

    def test_teardown_orphan_does_not_remove_winner(self) -> None:
        """An orphan persistence instance calling _teardown does not remove the winning instance."""
        from plugin.writer.locale import grammar_persistence as gp

        model = MagicMock()
        gp.grammar_registry.clear_all()
        try:
            winner = gp.get_persistence("doc-orphan", model=model)
            assert winner is not None
            assert gp.grammar_registry.doc_persistence_instances.get("doc-orphan") is winner

            orphan = gp.DocumentPersistence("doc-orphan")
            orphan._teardown()

            assert gp.grammar_registry.doc_persistence_instances.get("doc-orphan") is winner
            assert not winner._teardown_done
            assert winner._doc_listener is not None
        finally:
            gp.grammar_registry.clear_all()

    def test_late_bind_preserves_live_session_rows(self) -> None:
        """A late bind merges missing blob rows without overwriting live session rows."""
        from plugin.writer.locale import grammar_persistence as gp

        model = MagicMock()
        gp.grammar_registry.clear_all()
        try:
            dp = gp.DocumentPersistence("doc-late")
            dp.put("fp_live", "en-US", [])

            blob = {
                "version": 4,
                "model": "test-checker",
                "locales": {"en-US": {"good": ["fp_blob"], "bad": {}}},
            }
            with patch("plugin.doc.udprops.get_document_property", return_value=json.dumps(blob)), \
                 patch("plugin.writer.locale.grammar_settings.checker_identity", return_value="test-checker"):
                dp._bind_model(model)

            assert dp.get("fp_live", "en-US") == []
            assert dp.get("fp_blob", "en-US") == []
        finally:
            gp.grammar_registry.clear_all()

    def test_save_persists_only_accessed_rows(self) -> None:
        """Save must persist only session-accessed rows."""
        from plugin.writer.locale import grammar_persistence as gp

        model = MagicMock()
        gp.grammar_registry.clear_all()
        try:
            dp = gp.DocumentPersistence("doc-compress", model=model)
            dp._entries["fp_unaccessed"] = {"en-US": [{"s": 0, "l": 2, "g": ["a"]}]}
            dp.put("fp_accessed", "en-US", [{"s": 3, "l": 4, "g": ["b"]}])

            with patch("plugin.doc.udprops.set_document_property") as mock_set, \
                 patch("plugin.writer.locale.grammar_settings.checker_identity", return_value="test-checker"):
                dp._persist_to_udprops()

            assert mock_set.called
            payload = json.loads(mock_set.call_args[0][2])
            bad_rows = payload["locales"]["en-US"]["bad"]
            assert "fp_accessed" in bad_rows
            assert "fp_unaccessed" not in bad_rows
        finally:
            gp.grammar_registry.clear_all()

    def test_compress_and_decompress_error(self) -> None:
        from plugin.writer.locale import grammar_persistence as gp

        original = {
            "n_error_start": 10,
            "n_error_length": 5,
            "suggestions": ["hello", "hi"],
            "short_comment": "comment",
            "full_comment": "long comment",
            "rule_identifier": "rule1",
            "extra_key": "stays_same",
        }
        compressed = gp.compress_error(original)
        assert compressed == {
            "s": 10,
            "l": 5,
            "g": ["hello", "hi"],
            "c": "comment",
            "f": "long comment",
            "r": "rule1",
            "extra_key": "stays_same",
        }
        decompressed = gp.decompress_error(compressed)
        assert decompressed == original

    def test_load_drops_malformed_rows_and_later_valid_load_replaces(self) -> None:
        """Malformed good, bad, and ignored_rules entries are dropped without raising."""
        from plugin.writer.locale import grammar_persistence as gp

        model = MagicMock()
        gp.grammar_registry.clear_all()
        try:
            malformed_blob = {
                "version": 4,
                "model": "test-checker",
                "locales": {
                    "en-US": {
                        "good": [1],
                        "bad": {1: []},
                    }
                },
                "ignored_rules": [{}],
            }
            with patch("plugin.doc.udprops.get_document_property", return_value=json.dumps(malformed_blob)), \
                 patch("plugin.writer.locale.grammar_settings.checker_identity", return_value="test-checker"):
                dp = gp.DocumentPersistence("doc-malformed", model=model)

            assert len(dp._entries) == 0
            assert len(dp._ignored_rules) == 0

            valid_blob = {
                "version": 4,
                "model": "test-checker",
                "locales": {
                    "en-US": {
                        "good": ["fp_valid"],
                        "bad": {},
                    }
                },
                "ignored_rules": ["valid_rule"],
            }
            with patch("plugin.doc.udprops.get_document_property", return_value=json.dumps(valid_blob)), \
                 patch("plugin.writer.locale.grammar_settings.checker_identity", return_value="test-checker"):
                dp._load_from_udprops()

            assert "fp_valid" in dp._entries
            assert "valid_rule" in dp._ignored_rules
        finally:
            gp.grammar_registry.clear_all()

    def test_cache_max_chars_bound_on_load_and_save(self) -> None:
        """Raw property over GRAMMAR_CACHE_MAX_CHARS is not loaded; save skips if over."""
        from plugin.writer.locale import grammar_persistence as gp
        from plugin.writer.locale.grammar_proofread_locale import GRAMMAR_CACHE_MAX_CHARS

        model = MagicMock()
        gp.grammar_registry.clear_all()
        try:
            oversize_raw = " " * (GRAMMAR_CACHE_MAX_CHARS + 1)
            with patch("plugin.doc.udprops.get_document_property", return_value=oversize_raw), \
                 patch("json.loads") as mock_loads:
                dp = gp.DocumentPersistence("doc-oversize", model=model)
                mock_loads.assert_not_called()
                assert len(dp._entries) == 0

            with patch("plugin.doc.udprops.set_document_property") as mock_set, \
                 patch("json.dumps", return_value="x" * GRAMMAR_CACHE_MAX_CHARS), \
                 patch("plugin.writer.locale.grammar_settings.checker_identity", return_value="test"):
                dp.put("fp1", "en-US", [])
                dp._persist_to_udprops()
                assert mock_set.called

            with patch("plugin.doc.udprops.set_document_property") as mock_set, \
                 patch("json.dumps", return_value="x" * (GRAMMAR_CACHE_MAX_CHARS + 1)), \
                 patch("plugin.writer.locale.grammar_settings.checker_identity", return_value="test"):
                dp._persist_to_udprops()
                mock_set.assert_not_called()
        finally:
            gp.grammar_registry.clear_all()

    def test_unadopted_v3_legacy_row_omitted_from_save(self) -> None:
        """A v3 legacy row that was never adopted is absent from the saved locales map."""
        from plugin.writer.locale import grammar_persistence as gp

        model = MagicMock()
        gp.grammar_registry.clear_all()
        try:
            v3_blob = {
                "version": 3,
                "model": "test-checker",
                "good": ["fp_unadopted"],
                "bad": {},
            }
            with patch("plugin.doc.udprops.get_document_property", return_value=json.dumps(v3_blob)), \
                 patch("plugin.writer.locale.grammar_settings.checker_identity", return_value="test-checker"):
                dp = gp.DocumentPersistence("doc-v3", model=model)

            with patch("plugin.doc.udprops.set_document_property") as mock_set, \
                 patch("plugin.writer.locale.grammar_settings.checker_identity", return_value="test-checker"):
                dp._persist_to_udprops()

            assert mock_set.called
            saved_payload = json.loads(mock_set.call_args[0][2])
            assert saved_payload["locales"] == {}
        finally:
            gp.grammar_registry.clear_all()

    def test_bind_model_concurrent_load_no_deadlock(self) -> None:
        """_bind_model must not hold _lock while waiting for concurrent _load_from_udprops."""
        from plugin.writer.locale import grammar_persistence as gp

        model1 = MagicMock()
        model2 = MagicMock()
        gp.grammar_registry.clear_all()
        try:
            dp = gp.DocumentPersistence("doc-deadlock-test")

            load_started = threading.Event()
            load_blocker = threading.Event()
            orig_load = dp._load_from_udprops

            def blocking_load() -> None:
                load_started.set()
                load_blocker.wait(timeout=5)
                orig_load()

            object.__setattr__(dp, "_load_from_udprops", blocking_load)

            t1 = threading.Thread(target=dp._bind_model, args=(model1,))
            t2 = threading.Thread(target=dp._bind_model, args=(model2,))

            t1.start()
            assert load_started.wait(timeout=5)

            # Second thread calls _bind_model while t1 is inside _load_from_udprops
            t2.start()

            # Small sleep to ensure t2 has called _bind_model and reached _load_done.wait()
            import time
            time.sleep(0.05)

            # Release the load blocker; t1 proceeds to take _lock and finish.
            load_blocker.set()

            t1.join(timeout=5)
            t2.join(timeout=5)
            assert not t1.is_alive()
            assert not t2.is_alive()
        finally:
            gp.grammar_registry.clear_all()

    def test_persist_after_teardown_writes_nothing(self) -> None:
        from plugin.writer.locale import grammar_persistence as gp

        model = MagicMock()
        with patch("plugin.doc.udprops.get_document_property", return_value=None):
            dp = gp.DocumentPersistence("doc-torn", model=model)
        dp.put("fp", "en-US", [])
        dp._teardown()

        with patch("plugin.doc.udprops.set_document_property") as mock_set:
            dp._persist_to_udprops()
        mock_set.assert_not_called()

    def test_double_teardown_unregisters_listener_once(self) -> None:
        from plugin.writer.locale import grammar_persistence as gp

        model = MagicMock()
        with patch("plugin.doc.udprops.get_document_property", return_value=None):
            dp = gp.DocumentPersistence("doc-teardown-twice", model=model)
            dp._teardown()
            dp._teardown()
        assert model.removeDocumentEventListener.call_count == 1
        assert dp._teardown_done

    def test_bind_registers_listener_before_load_done(self) -> None:
        from plugin.writer.locale import grammar_persistence as gp

        model = MagicMock()
        seen: list[bool] = []
        with patch("plugin.doc.udprops.get_document_property", return_value=None):
            dp = gp.DocumentPersistence("doc-order")
        model.addDocumentEventListener.side_effect = lambda listener: seen.append(dp._load_done.is_set())
        dp._bind_model(model)
        assert seen == [False]
        assert dp._load_done.is_set()
        assert dp._doc_listener is not None





class _ModelWrapper:
    """Second PyUNO wrapper for one model: equal to the first, not the same Python object, no RuntimeUID."""

    def __init__(self, key: str) -> None:
        self.key = key

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _ModelWrapper) and other.key == self.key

    __hash__ = None  # type: ignore[assignment]


def test_persistence_for_model_matches_second_wrapper_without_runtime_uid() -> None:
    from plugin.writer.locale import grammar_persistence as gp

    gp.grammar_registry.doc_persistence_instances.clear()
    try:
        dp = gp.DocumentPersistence("doc-wrapper")
        dp.model = _ModelWrapper("doc")
        gp.grammar_registry.doc_persistence_instances["doc-wrapper"] = dp
        assert gp.persistence_for_model(_ModelWrapper("doc")) is dp
        assert gp.persistence_for_model(_ModelWrapper("other")) is None
    finally:
        gp.grammar_registry.clear_all()


def test_get_persistence_with_model_reopens_closed_doc_id() -> None:
    """Teardown closes doc_id for workers, while binding the same open model reopens it."""
    from plugin.writer.locale import grammar_persistence as gp

    doc_id = "doc-reopen-id"
    model = MagicMock()
    gp.grammar_registry.clear_all()
    try:
        with patch("plugin.doc.udprops.get_document_property", return_value=None):
            dp = gp.get_persistence(doc_id, model=model)
            assert dp is not None
            dp._teardown()

            assert gp.grammar_registry.is_document_closed(doc_id) is True
            assert gp.get_persistence(doc_id) is None

            reopened = gp.get_persistence(doc_id, model=model)
            assert reopened is not None
            assert reopened is not dp
            assert reopened.model is model
            assert gp.grammar_registry.is_document_closed(doc_id) is False
    finally:
        gp.grammar_registry.clear_all()
