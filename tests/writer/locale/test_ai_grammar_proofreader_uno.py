# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for the AI grammar proofreader (requires running LibreOffice)."""

from __future__ import annotations

from typing import Any
from plugin.writer.locale import grammar_ignore_rules as gir
from plugin.writer.locale import grammar_proofread_cache as gc
from plugin.writer.locale import grammar_proofread_text as gt
from plugin.framework.config import get_config, save
from plugin.testing_runner import native_test
from tests.harness.uno_profile_config import profile_setting
from tests.testing_utils import TestingFactory


def setup_grammar_proof_tests(_ctx: Any = None) -> Any:
    # This setting is a provider string now ("harper", "llm", "off", ...).
    # Saving it through get_config_bool() collapsed providers like "harper"
    # to False and teardown persisted the user's grammar checker as off.
    try:
        saved_enabled = get_config("doc.grammar_proofreader_enabled")
    except Exception:
        saved_enabled = "off"
    save({"doc.grammar_proofreader_enabled": "llm"})
    return saved_enabled


def teardown_grammar_proof_tests(saved_enabled: Any) -> None:
    save({"doc.grammar_proofreader_enabled": saved_enabled})
    gc.grammar_registry.clear_all()
    gir.ignore_rules_clear()


@native_test
def test_do_proofreading_returns_cached_errors(ctx: Any) -> None:
    import uno
    from plugin.writer.locale.ai_grammar_proofreader import WriterAgentAiGrammarProofreader

    saved_enabled = setup_grammar_proof_tests(ctx)
    try:
        pr = WriterAgentAiGrammarProofreader(ctx)
        loc = uno.createUnoStruct("com.sun.star.lang.Locale", "en", "US", "")
        text = "Hello they is fine."
        from dataclasses import asdict

        norms = gt.normalize_errors_for_text(
            text,
            [{"wrong": "they is", "correct": "they are", "type": "grammar", "reason": "agr"}],
            ctx=ctx,
            loc_key="en-US",
        )
        gc.cache_put_sentence("en-US", text, [asdict(n) for n in norms], doc_id="doc-42")

        res = pr.doProofreading("doc-42", text, loc, 0, len(text), ())
        assert res is not None
        errs = tuple(res.aErrors)
        assert len(errs) == 1
        e0 = errs[0]
        assert text[e0.nErrorStart : e0.nErrorStart + e0.nErrorLength] == "they is"
    finally:
        teardown_grammar_proof_tests(saved_enabled)


@native_test
def test_ignore_rule_filters_cached_error(ctx: Any) -> None:
    import uno
    from plugin.writer.locale.ai_grammar_proofreader import WriterAgentAiGrammarProofreader

    saved_enabled = setup_grammar_proof_tests(ctx)
    try:
        pr = WriterAgentAiGrammarProofreader(ctx)
        loc = uno.createUnoStruct("com.sun.star.lang.Locale", "en", "US", "")
        text = "Hello they is fine."
        from dataclasses import asdict

        norms = gt.normalize_errors_for_text(
            text,
            [{"wrong": "they is", "correct": "they are", "type": "grammar", "reason": "agr"}],
            ctx=ctx,
            loc_key="en-US",
        )
        assert len(norms) == 1
        rid = norms[0].rule_identifier
        gc.cache_put_sentence("en-US", text, [asdict(n) for n in norms], doc_id="doc-99")
        res1 = pr.doProofreading("doc-99", text, loc, 0, len(text), ())
        assert len(tuple(res1.aErrors)) == 1

        # Test runs headless without an active UI component. Mock the doc ID lookup.
        import unittest.mock
        with unittest.mock.patch.object(pr, "_resolve_doc_id_for_ignore", return_value="doc-99"):
            pr.ignoreRule(rid, loc)
        res2 = pr.doProofreading("doc-99", text, loc, 0, len(text), ())
        assert len(tuple(res2.aErrors)) == 0
        with unittest.mock.patch.object(pr, "_resolve_doc_id_for_ignore", return_value="doc-99"):
            pr.resetIgnoreRules()
        res3 = pr.doProofreading("doc-99", text, loc, 0, len(text), ())
        assert len(tuple(res3.aErrors)) == 1
    finally:
        teardown_grammar_proof_tests(saved_enabled)


@native_test
def test_incomplete_short_sentence_skips_before_cache_lookup(ctx: Any) -> None:
    import uno
    from plugin.writer.locale.ai_grammar_proofreader import WriterAgentAiGrammarProofreader

    saved_enabled = setup_grammar_proof_tests(ctx)
    try:
        pr = WriterAgentAiGrammarProofreader(ctx)
        loc = uno.createUnoStruct("com.sun.star.lang.Locale", "en", "US", "")
        text = "Too short clause"
        from dataclasses import asdict

        norms = gt.normalize_errors_for_text(
            text,
            [{"wrong": "short", "correct": "brief", "type": "style", "reason": "test"}],
            ctx=ctx,
            loc_key="en-US",
        )
        gc.cache_put_sentence("en-US", text, [asdict(n) for n in norms], doc_id="doc-123")

        res = pr.doProofreading("doc-123", text, loc, 0, len(text), ())
        assert len(tuple(res.aErrors)) == 0
    finally:
        teardown_grammar_proof_tests(saved_enabled)


@native_test
def test_incomplete_long_sentence_uses_cache_when_allowed(ctx: Any) -> None:
    import uno
    from plugin.writer.locale.ai_grammar_proofreader import WriterAgentAiGrammarProofreader

    saved_enabled = setup_grammar_proof_tests(ctx)
    try:
        pr = WriterAgentAiGrammarProofreader(ctx)
        loc = uno.createUnoStruct("com.sun.star.lang.Locale", "en", "US", "")
        text = "This is a long unfinished sentence with bad grammar they is here"
        from dataclasses import asdict

        norms = gt.normalize_errors_for_text(
            text,
            [{"wrong": "they is", "correct": "they are", "type": "grammar", "reason": "agr"}],
            ctx=ctx,
            loc_key="en-US",
        )
        gc.cache_put_sentence("en-US", text, [asdict(n) for n in norms], doc_id="doc-124")

        res = pr.doProofreading("doc-124", text, loc, 0, len(text), ())
        assert len(tuple(res.aErrors)) == 1
    finally:
        teardown_grammar_proof_tests(saved_enabled)


@native_test
def test_paragraph_two_cached_sentences_return_both_errors(ctx: Any) -> None:
    import uno
    from dataclasses import asdict
    from plugin.writer.locale.ai_grammar_proofreader import WriterAgentAiGrammarProofreader

    saved_enabled = setup_grammar_proof_tests(ctx)
    try:
        pr = WriterAgentAiGrammarProofreader(ctx)
        loc = uno.createUnoStruct("com.sun.star.lang.Locale", "en", "US", "")
        # Use words with 7+ alpha characters that exceed the 1-6 abbreviation threshold
        text = "Testing complete. Verification finished."
        sents = gt.split_into_sentences(ctx, "en-US", text)
        assert len(sents) >= 2
        for off, st in sents[:2]:
            wrong = "complete" if "Testing" in st else "finished"
            norms = gt.normalize_errors_for_text(
                st,
                [{"wrong": wrong, "correct": "x", "type": "style", "reason": "t"}],
                ctx=ctx,
                loc_key="en-US",
            )
            gc.cache_put_sentence("en-US", st, [asdict(n) for n in norms], doc_id="doc-pair")
        res = pr.doProofreading("doc-pair", text, loc, 0, len(text), ())
        assert len(tuple(res.aErrors)) == 2
    finally:
        teardown_grammar_proof_tests(saved_enabled)


@native_test
def test_incremental_nonzero_start_returns_only_overlapping_sentence(ctx: Any) -> None:
    import uno
    from dataclasses import asdict
    from plugin.writer.locale.ai_grammar_proofreader import WriterAgentAiGrammarProofreader

    saved_enabled = setup_grammar_proof_tests(ctx)
    try:
        pr = WriterAgentAiGrammarProofreader(ctx)
        loc = uno.createUnoStruct("com.sun.star.lang.Locale", "en", "US", "")
        # Use words with 7+ alpha characters that exceed the 1-6 abbreviation threshold
        text = "Testing. Verification. Complete. Finished."
        sents = gt.split_into_sentences(ctx, "en-US", text)
        assert len(sents) >= 3
        t_off, t_txt = sents[2]
        norms = gt.normalize_errors_for_text(
            t_txt,
            [{"wrong": "Complete", "correct": "complete", "type": "spelling", "reason": "t"}],
            ctx=ctx,
            loc_key="en-US",
        )
        gc.cache_put_sentence("en-US", t_txt, [asdict(n) for n in norms], doc_id="doc-inc")
        res = pr.doProofreading("doc-inc", text, loc, t_off, t_off + len(t_txt), ())
        errs = tuple(res.aErrors)
        assert len(errs) == 1
        assert text[errs[0].nErrorStart : errs[0].nErrorStart + errs[0].nErrorLength] == "Complete"
    finally:
        teardown_grammar_proof_tests(saved_enabled)


@native_test
def test_native_break_iterator_and_proofreader_emoji_utf16(ctx: Any) -> None:
    from dataclasses import asdict
    from plugin.writer.locale.ai_grammar_proofreader import WriterAgentAiGrammarProofreader

    saved_enabled = setup_grammar_proof_tests(ctx)
    try:
        bi, loc = gt.get_break_iterator_and_locale(ctx, "en-US")
        # Real BreakIterator.endOfSentence on "a👋b. C." returns UTF-16 units (ICU does not break before lowercase).
        # Tip: LO may include the trailing space (6) or not (5); slice in UTF-16 to check.
        sample = "a👋b. C."
        raw_end = bi.endOfSentence(sample, 0, loc)
        assert raw_end in (5, 6), raw_end
        assert sample.encode("utf-16le")[: raw_end * 2].decode("utf-16le").rstrip() == "a👋b."

        # split_into_sentences on "👋👋 Hi. Bye." returns "👋👋 Hi. " and "Bye."
        sents = gt.split_into_sentences(ctx, "en-US", "👋👋 Hi. Bye.")
        assert len(sents) == 2
        assert sents[0][1] == "👋👋 Hi. "
        assert sents[1][1] == "Bye."

        # doProofreading on "👋 they is fine." with cached error
        pr = WriterAgentAiGrammarProofreader(ctx)
        text = "👋 they is fine."
        norms = gt.normalize_errors_for_text(
            text,
            [{"wrong": "they is", "correct": "they are", "type": "grammar", "reason": "agr"}],
            ctx=ctx,
            loc_key="en-US",
        )
        gc.cache_put_sentence("en-US", text, [asdict(n) for n in norms], doc_id="doc-uno-emoji")
        res = pr.doProofreading("doc-uno-emoji", text, loc, 0, len(text), ())
        assert res is not None
        errs = tuple(res.aErrors)
        assert len(errs) == 1
        e0 = errs[0]
        # In UTF-16, 👋 is 2 units, space is 1 unit -> start is 3, length is 7
        u16_bytes = text.encode("utf-16le")
        u16_slice = u16_bytes[e0.nErrorStart * 2 : (e0.nErrorStart + e0.nErrorLength) * 2].decode("utf-16le")
        assert u16_slice == "they is"
    finally:
        teardown_grammar_proof_tests(saved_enabled)


@native_test(timeout=90)
def test_each_of_several_open_writers_binds_by_its_own_document_id(ctx: Any) -> None:
    import json
    import tempfile
    from pathlib import Path

    import uno
    from plugin.doc.udprops import get_document_property, set_document_property
    from plugin.framework.scratch_writer import close_scratch_document, load_scratch_document
    from plugin.framework.uno_context import get_desktop
    from plugin.writer.locale.ai_grammar_proofreader import IMPLEMENTATION_NAME, SERVICE_NAME
    from plugin.writer.locale.grammar_proofread_locale import (
        GRAMMAR_CACHE_VERSION,
        GRAMMAR_DOC_CACHE_UDPROP,
    )

    desktop = get_desktop(ctx)
    assert desktop is not None, "no Desktop from get_desktop(ctx)"
    lsm = ctx.ServiceManager.createInstanceWithContext("com.sun.star.linguistic2.LinguServiceManager", ctx)
    iterator = ctx.ServiceManager.createInstanceWithContext("com.sun.star.linguistic2.ProofreadingIterator", ctx)
    en_loc = uno.createUnoStruct("com.sun.star.lang.Locale", "en", "US", "")
    saved_services = tuple(lsm.getConfiguredServices(SERVICE_NAME, en_loc))
    hidden_pv = uno.createUnoStruct("com.sun.star.beans.PropertyValue", Name="Hidden", Value=True)

    docs_to_close: list[Any] = []
    writers: list[Any] = []
    scratch: Any = None
    try:
        # soffice binds and saves with its own config, so the provider must read "off"
        # there to match the payload's model "off". profile_setting waits out soffice's
        # 2 s config cache (plugin/framework/config.py:_load); without the wait the
        # earlier tests' "llm" can still be cached and _load_from_udprops drops the
        # ignore rules.
        with profile_setting("doc.grammar_proofreader_enabled", "off"):
            lsm.setConfiguredServices(SERVICE_NAME, en_loc, ())
            with tempfile.TemporaryDirectory() as tmp_dir:
                tmp_path = Path(tmp_dir)
                try:
                    for idx in range(3):
                        doc = desktop.loadComponentFromURL("private:factory/swriter", "_blank", 0, (hidden_pv,))
                        doc.getText().setString("The party of the first part agree.\n" * 20)
                        payload = {
                            "version": GRAMMAR_CACHE_VERSION,
                            "model": "off",
                            "locales": {},
                            "ignored_rules": [f"rule-{idx}"],
                        }
                        set_document_property(doc, GRAMMAR_DOC_CACHE_UDPROP, json.dumps(payload))
                        url = uno.systemPathToFileUrl(str(tmp_path / f"contract-{idx}.odt"))
                        doc.storeToURL(url, ())
                        TestingFactory.close_doc(doc)

                        vis_doc = desktop.loadComponentFromURL(url, "_blank", 0, ())
                        docs_to_close.append(vis_doc)
                        writers.append(vis_doc)

                    calc_doc = desktop.loadComponentFromURL("private:factory/scalc", "_blank", 0, ())
                    docs_to_close.append(calc_doc)
                    scratch = load_scratch_document(desktop, "private:factory/swriter")

                    lsm.setConfiguredServices(SERVICE_NAME, en_loc, (IMPLEMENTATION_NAME,))
                    # The automatic walk did not start in this harness (getFlatParagraphIterator(4, True)
                    # gives None, as it does with online spelling off), so the calls are direct. The
                    # several-queued-Writers case is pinned by
                    # test_ensure_persistence_bound_binds_each_of_several_unbound_writers.
                    for idx, writer in enumerate(writers):
                        fp = writer.getFlatParagraphIterator(4, False).getFirstPara()
                        assert fp is not None, f"contract-{idx}.odt: no first flat paragraph"
                        para_text = fp.getText()
                        iterator.checkSentenceAtPosition(writer, fp, para_text, en_loc, 0, len(para_text), 0)

                    for idx, writer in enumerate(writers):
                        set_document_property(writer, GRAMMAR_DOC_CACHE_UDPROP, "{}")
                        copy_url = uno.systemPathToFileUrl(str(tmp_path / f"copy-{idx}.odt"))
                        writer.storeToURL(copy_url, ())

                    lsm.setConfiguredServices(SERVICE_NAME, en_loc, ())
                    for idx in range(3):
                        copy_url = uno.systemPathToFileUrl(str(tmp_path / f"copy-{idx}.odt"))
                        reopened = desktop.loadComponentFromURL(copy_url, "_blank", 0, (hidden_pv,))
                        docs_to_close.append(reopened)
                        raw = get_document_property(reopened, GRAMMAR_DOC_CACHE_UDPROP)
                        assert raw is not None, f"copy-{idx}.odt: no {GRAMMAR_DOC_CACHE_UDPROP} property"
                        # "{}" means this Writer was never bound; [] with another "model" means soffice's
                        # checker identity differed and _load_from_udprops dropped the loaded ignore rules.
                        assert json.loads(raw).get("ignored_rules") == [f"rule-{idx}"], (
                            f"copy-{idx}.odt: expected ignored_rules ['rule-{idx}'], saved payload {raw!r}"
                        )
                finally:
                    for doc in docs_to_close:
                        try:
                            TestingFactory.close_doc(doc)
                        except Exception:
                            pass
                    if scratch is not None:
                        close_scratch_document(scratch)
    finally:
        try:
            lsm.setConfiguredServices(SERVICE_NAME, en_loc, saved_services)
        except Exception:
            pass
