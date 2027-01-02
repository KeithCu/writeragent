# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for ChatPanelFactory XUIElementFactory exceptions."""

from __future__ import annotations

import os
import tempfile
import time
from typing import Any
from unittest import TestCase

import uno
from com.sun.star.container import NoSuchElementException
from com.sun.star.lang import IllegalArgumentException

from plugin.chatbot.panel_factory import ChatPanelFactory
from plugin.doc.live_panels import open_writeragent_deck
from plugin.doc.udprops import get_document_property
from plugin.framework.uno_context import create_property_value, execute_dispatch, get_desktop
from plugin.testing_runner import native_test
from tests.testing_utils import TestingFactory


@native_test
def test_create_ui_element_declared_exceptions_uno(ctx: Any) -> None:
    """soffice receives the exception types XUIElementFactory.createUIElement declares."""
    factory = ChatPanelFactory(ctx)
    # Invocation lives in soffice, so each call goes out over URP and back into the factory.
    invocation = ctx.getServiceManager().createInstanceWithContext("com.sun.star.script.Invocation", ctx)
    remote = invocation.createInstanceWithArguments((factory,))
    with TestCase().assertRaises(NoSuchElementException) as unknown:
        remote.createUIElement("private:resource/toolpanel/Other", ())
    assert unknown.exception.Message == "Unknown resource: private:resource/toolpanel/Other"
    assert unknown.exception.Context is not None
    # Older pyuno (before LO 26.8 PyUNO_cmp) returns False comparing a URP proxy to a Python unohelper.Base.
    assert any(t.typeName == "com.sun.star.ui.XUIElementFactory" for t in unknown.exception.Context.getTypes())
    with TestCase().assertRaises(IllegalArgumentException) as no_parent:
        remote.createUIElement("private:resource/toolpanel/ChatPanel", ())
    assert no_parent.exception.Message == "ParentWindow is required"
    assert no_parent.exception.Context == unknown.exception.Context
    assert no_parent.exception.ArgumentPosition == 1


def _load_visible(ctx: Any, factory: str) -> Any:
    return get_desktop(ctx).loadComponentFromURL(
        factory,
        "_blank",
        0,
        (create_property_value("Hidden", False),),
    )


def _hide_sidebar(doc: Any) -> None:
    doc.getCurrentController().getSidebar().setVisible(False)


def _wait_session_id(doc: Any, timeout: float = 15.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        sid = str(get_document_property(doc, "WriterAgentSessionID", "") or "")
        if sid:
            return sid
        time.sleep(0.1)
    return str(get_document_property(doc, "WriterAgentSessionID", "") or "")


def _open_sidebar_and_wait(ctx: Any, doc: Any) -> str:
    open_writeragent_deck(ctx, doc.getCurrentController())
    sid = _wait_session_id(doc)
    assert sid, "sidebar did not stamp WriterAgentSessionID"
    return sid


def _switch_to_property_deck(ctx: Any, doc: Any) -> None:
    """Leave WriterAgentDeck so the next document of this application does not restore it.

    LibreOffice saves the last active deck per application in
    SidebarController::saveDeckState (sfx2/source/sidebar/SidebarController.cxx).
    """
    execute_dispatch(ctx, doc.getCurrentController(), ".uno:SidebarDeck.PropertyDeck")


@native_test
def test_new_writer_is_unmodified_after_sidebar_open(ctx: Any) -> None:
    """Opening the chat sidebar must not ask to save an untouched Writer document."""
    doc = _load_visible(ctx, "private:factory/swriter")
    try:
        _hide_sidebar(doc)
        assert not str(get_document_property(doc, "WriterAgentSessionID", "") or "")
        assert doc.isModified() is False
        _open_sidebar_and_wait(ctx, doc)
        assert doc.isModified() is False
        _switch_to_property_deck(ctx, doc)
    finally:
        TestingFactory.close_doc(doc)


@native_test
def test_saved_writer_is_unmodified_after_sidebar_open(ctx: Any) -> None:
    """Opening the sidebar on a saved Writer file must leave it unmodified."""
    doc = _load_visible(ctx, "private:factory/swriter")
    reloaded = None
    try:
        _hide_sidebar(doc)
        with tempfile.TemporaryDirectory() as tmp:
            url = uno.systemPathToFileUrl(os.path.join(tmp, "clean.odt"))
            doc.storeToURL(url, ())
            TestingFactory.close_doc(doc)
            doc = None
            reloaded = get_desktop(ctx).loadComponentFromURL(
                url,
                "_blank",
                0,
                (create_property_value("Hidden", False),),
            )
            _hide_sidebar(reloaded)
            assert not str(get_document_property(reloaded, "WriterAgentSessionID", "") or "")
            assert reloaded.isModified() is False
            _open_sidebar_and_wait(ctx, reloaded)
            assert get_document_property(reloaded, "WriterAgentSessionURL") == url
            assert reloaded.isModified() is False
            _switch_to_property_deck(ctx, reloaded)
    finally:
        if doc is not None:
            TestingFactory.close_doc(doc)
        if reloaded is not None:
            TestingFactory.close_doc(reloaded)


@native_test
def test_modified_writer_stays_modified_after_sidebar_open(ctx: Any) -> None:
    """Restoring isModified after sidebar session writes must not clear a real edit."""
    doc = _load_visible(ctx, "private:factory/swriter")
    try:
        _hide_sidebar(doc)
        text = doc.getText()
        text.insertString(text.getEnd(), "edited", False)
        assert doc.isModified() is True
        _open_sidebar_and_wait(ctx, doc)
        assert doc.isModified() is True
        _switch_to_property_deck(ctx, doc)
    finally:
        TestingFactory.close_doc(doc)


def _save_untitled_with_sidebar(ctx: Any, doc: Any, url: str, args: tuple[Any, ...]) -> str:
    _hide_sidebar(doc)
    _open_sidebar_and_wait(ctx, doc)
    doc.storeAsURL(url, args)
    assert get_document_property(doc, "WriterAgentSessionURL") == url
    assert doc.isModified() is False
    return str(get_document_property(doc, "WriterAgentSessionID", "") or "")


@native_test
def test_untitled_save_persists_session_url_uno(ctx: Any) -> None:
    """A copy made right after the first save gets its own id; the next save writes the URL."""
    import shutil

    doc = _load_visible(ctx, "private:factory/swriter")
    reloaded = None
    copied = None
    try:
        with tempfile.TemporaryDirectory() as tmp:
            odt = uno.systemPathToFileUrl(os.path.join(tmp, "original.odt"))
            sid = _save_untitled_with_sidebar(ctx, doc, odt, ())
            copy_path = os.path.join(tmp, "copy.odt")
            shutil.copy(uno.fileUrlToSystemPath(odt), copy_path)
            copy_url = uno.systemPathToFileUrl(copy_path)
            copied = get_desktop(ctx).loadComponentFromURL(
                copy_url,
                "_blank",
                0,
                (create_property_value("Hidden", False),),
            )
            _hide_sidebar(copied)
            copy_sid = _open_sidebar_and_wait(ctx, copied)
            assert copy_sid != sid
            _switch_to_property_deck(ctx, copied)
            text = doc.getText()
            text.insertString(text.getEnd(), "more", False)
            doc.storeSelf(())
            _switch_to_property_deck(ctx, doc)
            TestingFactory.close_doc(doc)
            doc = None
            reloaded = get_desktop(ctx).loadComponentFromURL(
                odt,
                "_blank",
                0,
                (create_property_value("Hidden", False),),
            )
            assert get_document_property(reloaded, "WriterAgentSessionURL") == odt
    finally:
        if doc is not None:
            TestingFactory.close_doc(doc)
        if reloaded is not None:
            TestingFactory.close_doc(reloaded)
        if copied is not None:
            TestingFactory.close_doc(copied)


@native_test
def test_save_as_with_sidebar_updates_session_identity_uno(ctx: Any) -> None:
    """File Save As with the sidebar open restamps session id and URL for the new file."""
    import hashlib

    doc = _load_visible(ctx, "private:factory/swriter")
    reloaded = None
    try:
        _hide_sidebar(doc)
        with tempfile.TemporaryDirectory() as tmp:
            first = uno.systemPathToFileUrl(os.path.join(tmp, "contract_a.odt"))
            second = uno.systemPathToFileUrl(os.path.join(tmp, "contract_b.odt"))
            doc.storeAsURL(first, ())
            first_sid = _open_sidebar_and_wait(ctx, doc)
            doc.storeAsURL(second, ())
            expect = hashlib.sha256(second.encode("utf-8")).hexdigest()
            assert get_document_property(doc, "WriterAgentSessionID") == expect
            assert get_document_property(doc, "WriterAgentSessionURL") == second
            assert get_document_property(doc, "WriterAgentSessionID") != first_sid
            assert doc.isModified() is False
            _switch_to_property_deck(ctx, doc)
            TestingFactory.close_doc(doc)
            doc = None
            reloaded = get_desktop(ctx).loadComponentFromURL(
                second,
                "_blank",
                0,
                (create_property_value("Hidden", False),),
            )
            _hide_sidebar(reloaded)
            reopened_sid = _open_sidebar_and_wait(ctx, reloaded)
            assert reopened_sid == expect
    finally:
        if doc is not None:
            TestingFactory.close_doc(doc)
        if reloaded is not None:
            TestingFactory.close_doc(reloaded)


@native_test
def test_untitled_docx_save_persists_session_url_uno(ctx: Any) -> None:
    """A .docx copy made right after the first save gets its own id."""
    import shutil

    doc = _load_visible(ctx, "private:factory/swriter")
    copied = None
    try:
        with tempfile.TemporaryDirectory() as tmp:
            docx = uno.systemPathToFileUrl(os.path.join(tmp, "original.docx"))
            sid = _save_untitled_with_sidebar(
                ctx,
                doc,
                docx,
                (create_property_value("FilterName", "MS Word 2007 XML"),),
            )
            copy_path = os.path.join(tmp, "copy.docx")
            shutil.copy(uno.fileUrlToSystemPath(docx), copy_path)
            copy_url = uno.systemPathToFileUrl(copy_path)
            copied = get_desktop(ctx).loadComponentFromURL(
                copy_url,
                "_blank",
                0,
                (create_property_value("Hidden", False),),
            )
            _hide_sidebar(copied)
            copy_sid = _open_sidebar_and_wait(ctx, copied)
            assert copy_sid != sid
            _switch_to_property_deck(ctx, copied)
            _switch_to_property_deck(ctx, doc)
    finally:
        if doc is not None:
            TestingFactory.close_doc(doc)
        if copied is not None:
            TestingFactory.close_doc(copied)


@native_test
def test_new_calc_is_unmodified_after_sidebar_open(ctx: Any) -> None:
    """Opening the chat sidebar must not ask to save an untouched spreadsheet."""
    doc = _load_visible(ctx, "private:factory/scalc")
    try:
        _hide_sidebar(doc)
        assert not str(get_document_property(doc, "WriterAgentSessionID", "") or "")
        assert doc.isModified() is False
        _open_sidebar_and_wait(ctx, doc)
        assert doc.isModified() is False
        _switch_to_property_deck(ctx, doc)
    finally:
        TestingFactory.close_doc(doc)
