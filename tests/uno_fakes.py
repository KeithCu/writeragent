# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared test fakes and stand-ins for PyUNO runtime behaviour."""

from __future__ import annotations


# Keep this exact function name: _exception_leaving_native_doc (tests/testing_utils.py)
# recognises a pyuno exception by type(exc).__setattr__.__name__ == "_uno_struct__setattr__".
def _uno_struct__setattr__(self: object, name: str, value: object) -> None:
    if name == "__traceback__":
        raise RuntimeError(
            f"Couldn't convert {value!r} to a UNO type; caught exception: <class 'AttributeError'>: 'traceback' object has no attribute 'getTypes'"
        )
    object.__setattr__(self, name, value)


class PyUnoSimulatedException(Exception):
    """Simulates a PyUNO exception whose __setattr__ delegates to a UNO struct.

    CPython generator context managers assign ``exc.__traceback__ = traceback``
    during unwinding in ``_GeneratorContextManager.__exit__``. In PyUNO, exception
    types route attribute assignments through ``_uno_struct__setattr__`` into the
    underlying UNO struct, which fails to convert the traceback object and raises
    a RuntimeError ("Couldn't convert <traceback object> to a UNO type").
    """

    __setattr__ = _uno_struct__setattr__  # type: ignore[assignment]


class FakeLineSpacing:
    """Stands in for ``com.sun.star.style.LineSpacing`` when pytest has no real UNO structs.

    Both fields start at 0, matching the real IDL struct defaults
    (``offapi/com/sun/star/style/LineSpacing.idl``).
    """

    def __init__(self) -> None:
        self.Mode = 0
        self.Height = 0
