# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Stage a LibrePy tree and install UNO stubs for isolated import tests."""

from __future__ import annotations

from pathlib import Path

from scripts.build_librepy_oxt import stage_librepy_plugin_tree
from scripts.build_oxt import sync_vendor_into_lib
from scripts.librepy_bundle_paths import LIBREPY_VENDOR_PACKAGES

_REPO_ROOT = Path(__file__).resolve().parents[2]

# Isolated subprocesses that import staged plugin modules need these UNO stand-ins.
UNO_STUB_SOURCE = r'''
import sys, types

uno = types.ModuleType("uno")
unohelper = types.ModuleType("unohelper")
class _Base: pass
class _ImplementationHelper:
    def addImplementation(self, *args, **kwargs): return None
unohelper.Base = _Base
unohelper.ImplementationHelper = _ImplementationHelper
sys.modules["uno"] = uno
sys.modules["unohelper"] = unohelper

for name in (
    "com", "com.sun", "com.sun.star",
    "com.sun.star.awt", "com.sun.star.awt.FontSlant", "com.sun.star.awt.grid", "com.sun.star.awt.tree",
    "com.sun.star.beans", "com.sun.star.container", "com.sun.star.datatransfer",
    "com.sun.star.datatransfer.clipboard",
    "com.sun.star.document", "com.sun.star.drawing", "com.sun.star.frame",
    "com.sun.star.lang", "com.sun.star.sheet", "com.sun.star.sheet.FormulaResult",
    "com.sun.star.style", "com.sun.star.style.BreakType",
    "com.sun.star.system",
    "com.sun.star.table", "com.sun.star.table.CellContentType", "com.sun.star.table.CellHoriJustify",
    "com.sun.star.task", "com.sun.star.text",
    "com.sun.star.text.ControlCharacter", "com.sun.star.text.TextContentAnchorType",
    "com.sun.star.ui", "com.sun.star.ui.ContextMenuInterceptorAction",
    "com.sun.star.uno", "com.sun.star.util", "com.sun.star.view", "com.sun.star.xml",
    "com.sun.star.linguistic2",
):
    mod = types.ModuleType(name)
    mod.__path__ = []
    sys.modules[name] = mod

for name in list(sys.modules):
    if "." in name and name.startswith("com."):
        parent_name, child_name = name.rsplit(".", 1)
        if parent_name in sys.modules:
            setattr(sys.modules[parent_name], child_name, sys.modules[name])

def _iface(mod_name, attr):
    cls = type(attr, (), {})
    setattr(sys.modules[mod_name], attr, cls)

for mod_name in list(sys.modules):
    if mod_name.startswith("com.sun.star"):
        for attr in (
            "AS_CHARACTER", "AT_CHARACTER", "AT_PARAGRAPH", "AT_PAGE", "AT_FRAME", "PARAGRAPH_BREAK", "APPEND_PARAGRAPH",
            "DisposedException", "NoSuchElementException", "IllegalArgumentException",
            "RuntimeException", "Exception",
            "XDispatch", "XDispatchProvider", "XInitialization", "XServiceInfo",
            "XJob", "XJobExecutor", "XModifyListener", "XCloseListener",
            "XTerminateListener", "DispatchDescriptor", "PropertyValue", "NamedValue",
            "XControlModel", "XControl", "XWindow", "XActionListener", "XItemListener",
            "XTextListener", "XTextComponent", "XListBox", "XComboBox", "XCheckBox", "XRadioButton",
            "XDialog", "XDialogProvider2", "XTopWindow", "XTopWindowListener",
            "XSidebarPanel", "XToolPanel", "XUIElement", "XUIElementFactory",
            "Size", "Point", "FontWeight",
            "NONE", "OBLIQUE", "ITALIC",
            "EMPTY", "VALUE", "TEXT", "FORMULA", "ERROR",
            "CENTER", "LEFT", "RIGHT", "BLOCK", "STANDARD",
            "EmptyUndoStackException", "MalformedNumberFormatException", "NotNumericException",
            "BorderLineStyle", "CellRangeAddress", "TableSortField",
            "ActionTriggerSeparatorType", "XContextMenuInterceptor", "IGNORED", "CONTINUE_MODIFIED",
            "AttributeData", "SystemShellExecuteFlags", "XTransferable", "DataFlavor",
            "XUndoAction", "XUndoManagerListener", "ImageType", "Rectangle",
            "XProofreader", "XSupportedLocales", "XLinguServiceEventBroadcaster",
            "XServiceDisplayName", "XServiceName", "XFlatParagraph",
            "UnknownPropertyException", "URL", "XPropertySet",
        ):
            _iface(mod_name, attr)
'''


def stage_librepy_bundle(tmp_path: Path) -> Path:
    """Copy the LibrePy plugin tree into *tmp_path* with a stub manifest."""
    staged = tmp_path / "staged"
    stage_librepy_plugin_tree(str(_REPO_ROOT), str(staged))

    (staged / "plugin" / "_manifest.py").write_text(
        '"""Slim LibrePy test manifest."""\nMODULES = {}\n',
        encoding="utf-8",
    )

    sync_vendor_into_lib(
        str(_REPO_ROOT / "vendor"),
        str(staged / "plugin" / "lib"),
        prune_websockets=False,
        only=LIBREPY_VENDOR_PACKAGES,
    )

    # In production LibrePy builds, thread_guard is replaced with release stubs.
    from scripts.strip_code import replace_thread_guard_implementation

    replace_thread_guard_implementation(str(staged))
    return staged
