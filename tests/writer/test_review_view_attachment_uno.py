# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for review_view_attachment scratch-document exclusion."""

from __future__ import annotations

import contextlib
from unittest.mock import patch

from plugin.framework.scratch_writer import close_scratch_document, load_scratch_document, new_blank_writer
from plugin.framework.uno_context import create_property_value, get_desktop
from plugin.framework.uno_listeners import install_view_doc_listener
from plugin.testing_runner import native_test
from plugin.writer import review_view_attachment as rva
from tests.testing_utils import TestingFactory


def _quietly(fn, *args):
    """Run one cleanup step so a failure in it does not skip the steps after it."""
    try:
        fn(*args)
    except Exception:
        pass


@contextlib.contextmanager
def _runner_listener_detached(broadcaster):
    """Take the runner's own review listener off the broadcaster, so only the listener under test attaches views."""
    prior = rva._doc_listener
    if prior is not None:
        broadcaster.removeDocumentEventListener(prior)
    rva._doc_listener = None
    try:
        yield
    finally:
        rva._doc_listener = prior
        if prior is not None:
            broadcaster.addDocumentEventListener(prior)


@native_test
def test_review_view_attachment_skips_scratch_and_attaches_user_hidden_uno(ctx):
    broadcaster = ctx.getServiceManager().createInstanceWithContext(
        "com.sun.star.frame.GlobalEventBroadcaster", ctx
    )
    with _runner_listener_detached(broadcaster):
        listener = install_view_doc_listener(
            ctx,
            rva._register_after_scratch_loads,
            "test_review_view_attachment_uno",
            on_unload=rva._on_document_unload,
        )
        assert listener is not None
        scratch = None
        user_hidden = None
        try:
            scratch = new_blank_writer(ctx)
            assert scratch is not None
            assert rva.attachment_key(scratch) not in rva._attachments
            rva.register_controller(scratch.getCurrentController())
            assert rva.attachment_key(scratch) not in rva._attachments

            user_hidden = _open_hidden_writer(get_desktop(ctx))
            assert user_hidden is not None
            assert rva.attachment_key(user_hidden) in rva._attachments
        finally:
            _quietly(broadcaster.removeDocumentEventListener, listener)
            if scratch is not None:
                _quietly(close_scratch_document, scratch)
            if user_hidden is not None:
                _quietly(TestingFactory.close_doc, user_hidden)


def _open_hidden_writer(desktop):
    return desktop.loadComponentFromURL(
        "private:factory/swriter",
        "_blank",
        0,
        (create_property_value("Hidden", True),),
    )


class _UserDocFirstDesktop:
    """Desktop stand-in that opens a user document inside the scratch load, then loads the scratch document."""

    def __init__(self, desktop):
        self.desktop = desktop
        self.user = None

    def loadComponentFromURL(self, url, target, flags, props):  # noqa: N802 -- UNO method name
        self.user = _open_hidden_writer(self.desktop)
        assert self.user is not None
        # OnViewCreated for the user view arrived during this call; registration waits for the scratch load.
        assert rva.attachment_key(self.user) not in rva._attachments
        return self.desktop.loadComponentFromURL(url, target, flags, props)


@native_test
def test_user_view_opened_during_scratch_load_registers_after_it_uno(ctx):
    broadcaster = ctx.getServiceManager().createInstanceWithContext(
        "com.sun.star.frame.GlobalEventBroadcaster", ctx
    )
    with _runner_listener_detached(broadcaster):
        listener = install_view_doc_listener(
            ctx,
            rva._register_after_scratch_loads,
            "test_review_view_attachment_uno",
            on_unload=rva._on_document_unload,
        )
        assert listener is not None
        nesting = _UserDocFirstDesktop(get_desktop(ctx))
        scratch = None
        try:
            scratch = load_scratch_document(nesting, "private:factory/swriter")
            assert scratch is not None
            assert rva.attachment_key(nesting.user) in rva._attachments
            assert rva.attachment_key(scratch) not in rva._attachments
        finally:
            _quietly(broadcaster.removeDocumentEventListener, listener)
            if scratch is not None:
                _quietly(close_scratch_document, scratch)
            if nesting.user is not None:
                _quietly(TestingFactory.close_doc, nesting.user)


@native_test
def test_install_skips_scratch_views_and_registers_user_views_uno(ctx):
    broadcaster = ctx.getServiceManager().createInstanceWithContext(
        "com.sun.star.frame.GlobalEventBroadcaster", ctx
    )
    with _runner_listener_detached(broadcaster):
        scratch = None
        user_hidden = None
        # The initial sweep would attach to documents other tests left open; only the listener is under test.
        with patch.object(rva, "_sweep_open_frames"):
            rva.install(ctx)
        listener = rva._doc_listener
        try:
            assert listener is not None
            scratch = new_blank_writer(ctx)
            assert scratch is not None
            assert rva.attachment_key(scratch) not in rva._attachments

            user_hidden = _open_hidden_writer(get_desktop(ctx))
            assert user_hidden is not None
            assert rva.attachment_key(user_hidden) in rva._attachments
        finally:
            if listener is not None:
                _quietly(broadcaster.removeDocumentEventListener, listener)
            if scratch is not None:
                _quietly(close_scratch_document, scratch)
            if user_hidden is not None:
                _quietly(TestingFactory.close_doc, user_hidden)
