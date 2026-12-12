# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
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
"""Draw module — tools for Draw/Impress document manipulation."""

from typing import Any

from plugin.framework.module_base import ModuleBase


class DrawModule(ModuleBase):
    """Registers Draw/Impress tools for shapes, pages/slides."""

    def initialize(self, services: Any) -> None:
        # Not shipping: transform.py is a ToolBaseDummy tool, so discovery
        # would import transform_engine for a class the registry drops.
        services.tools.auto_discover_package(__name__, skip=frozenset({"transform"}))
        # lazy: ppt_master's adapters import plugin.draw.bridge, so a top-level import here cycles when ppt_master loads first.
        from plugin.ppt_master import tools as ppt_master_tools

        services.tools.auto_discover(ppt_master_tools)
