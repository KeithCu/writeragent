# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Fake document-properties `UserDefinedProperties` bag (a PropertyBag without XNameAccess) for udprops callers' unit tests."""


from types import SimpleNamespace


_PY_TYPE_TO_UNO: dict[type, str] = {
    bool: "boolean",
    float: "double",
    int: "long",
    str: "string",
}


class _UserDefinedPropertySetInfo:
    def __init__(self, owner):
        self._owner = owner

    def hasPropertyByName(self, name):
        return name in self._owner.values

    def getProperties(self):
        class _Prop:
            def __init__(self, name, value):
                self.Name = name
                self.Type = SimpleNamespace(typeName=_PY_TYPE_TO_UNO.get(type(value), "string"))

        return tuple(_Prop(name, value) for name, value in self._owner.values.items())


class UserDefinedProperties:
    """Mirrors LibreOffice's ``UserDefinedProperties`` (``PropertyBag``).

    Real bag exposes ``getPropertySetInfo()`` + ``addProperty`` + ``setPropertyValue``
    + ``getPropertyValue``, but NOT ``hasByName`` (it is not an ``XNameAccess``).
    """

    def __init__(self):
        self.values = {}
        self.add_calls = []
        self.set_calls = []

    def getPropertySetInfo(self):
        return _UserDefinedPropertySetInfo(self)

    def addProperty(self, name, _attrs, value):
        if name in self.values:
            raise RuntimeError("Property name or handle already used")
        self.add_calls.append((name, value))
        self.values[name] = value

    def setPropertyValue(self, name, value):
        if name not in self.values:
            raise RuntimeError("Unknown property")
        self.set_calls.append((name, value))
        self.values[name] = value
        return None

    def getPropertyValue(self, name):
        if name not in self.values:
            raise RuntimeError("Unknown property")
        return self.values[name]


class DocWithUserDefinedProperties:
    def __init__(self, props):
        self._props = props

    def getDocumentProperties(self):
        class _DocProps:
            def __init__(self, user_props):
                self.UserDefinedProperties = user_props

        return _DocProps(self._props)
