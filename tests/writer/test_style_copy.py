# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
from unittest.mock import MagicMock, patch

import pytest

from plugin.tests.testing_utils import DisposedException


def test_copy_direct_style_properties_reraises_disposed():
    from types import SimpleNamespace

    from plugin.framework.errors import DocumentDisposedError
    from plugin.writer.style_copy import copy_direct_style_properties

    props = [SimpleNamespace(Name="CharWeight", Attributes=0)]

    source = MagicMock()
    source.getPropertySetInfo.side_effect = DisposedException("gone")
    with pytest.raises(DocumentDisposedError):
        copy_direct_style_properties(source, MagicMock())

    source = MagicMock()
    source.getPropertySetInfo.return_value.getProperties.return_value = props
    source.getPropertyState.side_effect = DisposedException("gone")
    with pytest.raises(DocumentDisposedError):
        copy_direct_style_properties(source, MagicMock())

    source = MagicMock()
    source.getPropertySetInfo.return_value.getProperties.return_value = props
    source.getPropertyState.return_value = SimpleNamespace(value="DIRECT_VALUE")
    source.getPropertyValue.return_value = 150
    with patch("plugin.writer.style_copy.set_para_props", side_effect=DisposedException("gone")):
        with pytest.raises(DocumentDisposedError):
            copy_direct_style_properties(source, MagicMock())

    # Ordinary failures stay best-effort.
    source = MagicMock()
    source.getPropertySetInfo.return_value.getProperties.return_value = props
    source.getPropertyState.side_effect = RuntimeError("no such property")
    copied, skipped = copy_direct_style_properties(source, MagicMock())
    assert copied == [] and skipped == ["CharWeight"]
