"""Unit tests for ``plugin.writer.bookmark_restore``."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from plugin.tests.testing_utils import DisposedException


def test_dispose_bookmarks_propagates_disposed_exception():
    from plugin.writer.bookmark_restore import dispose_bookmarks

    model = MagicMock()
    model.getBookmarks().hasByName.return_value = True
    model.getBookmarks().getByName.return_value.dispose.side_effect = DisposedException("gone")

    with pytest.raises(DisposedException):
        dispose_bookmarks(model, ["X"])
