"""LibrePy build-core: slim gettext catalogs from bundled sources only."""

from __future__ import annotations

import glob
import subprocess
import sys
from pathlib import Path

import polib
import pytest

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from scripts.build_librepy_locales import _extract_python_msgids, _merge_librepy_yaml_into_pot, _write_pot, _xdl_paths

LIBREPY_POT = _REPO / "build" / "generated" / "librepy.pot"
FULL_POT = _REPO / "locales" / "writeragent.pot"
LIBREPY_LOCALES = _REPO / "build" / "generated" / "locales"

pytestmark = [
    pytest.mark.xdist_group("serial_build"),
]


def _ensure_manifest_core() -> None:
    build_script = _REPO / "scripts" / "build_librepy_oxt.py"
    subprocess.run(
        [
            sys.executable,
            str(build_script),
            "--manifest-only",
        ],
        cwd=_REPO,
        check=True,
    )


def _ensure_librepy_locales() -> None:
    if not LIBREPY_POT.is_file():
        _ensure_manifest_core()
        subprocess.run(
            [sys.executable, str(_REPO / "scripts" / "build_librepy_locales.py")],
            cwd=_REPO,
            check=True,
        )


@pytest.fixture(scope="module")
def librepy_pot_msgids() -> set[str]:
    _ensure_librepy_locales()
    pot = polib.pofile(str(LIBREPY_POT))
    return {e.msgid for e in pot if e.msgid}


@pytest.mark.integration
def test_librepy_pot_smaller_than_full_catalog(librepy_pot_msgids: set[str]) -> None:
    if not FULL_POT.is_file():
        pytest.skip("writeragent.pot not present")
    full = polib.pofile(str(FULL_POT))
    full_count = sum(1 for e in full if e.msgid)
    assert len(librepy_pot_msgids) < full_count


@pytest.mark.integration
def test_librepy_pot_excludes_writeragent_only_string(librepy_pot_msgids: set[str]) -> None:
    assert "Accept" not in librepy_pot_msgids


@pytest.mark.integration
def test_librepy_pot_includes_core_string(librepy_pot_msgids: set[str]) -> None:
    assert "Python Settings" in librepy_pot_msgids
    assert "OCR settings..." in librepy_pot_msgids
    assert "Run Python Script..." in librepy_pot_msgids
    assert "Run All" in librepy_pot_msgids
    assert "Report bug..." in librepy_pot_msgids


@pytest.mark.integration
def test_librepy_locales_compile_mo_files() -> None:
    _ensure_librepy_locales()
    mo_files = glob.glob(str(LIBREPY_LOCALES / "*" / "LC_MESSAGES" / "writeragent.mo"))
    assert mo_files, "expected filtered writeragent.mo under build/generated/locales/"


def test_build_librepy_locales_does_not_invoke_gnu_gettext() -> None:
    """GHA 33780509372: Windows CI has no xgettext/msgfmt on PATH after choco || true."""
    text = (_REPO / "scripts" / "build_librepy_locales.py").read_text(encoding="utf-8")
    assert "subprocess" not in text
    assert "shutil.which" not in text
    assert '["xgettext"' not in text
    assert '["msgfmt"' not in text


def test_extract_python_msgids_reads_underscore_calls(tmp_path: Path) -> None:
    src = tmp_path / "sample.py"
    src.write_text(
        '_( "Plain" )\n'
        "_('BoldBit')\n"
        '_(\n    "multiline"\n)\n'
        'N_("Kept")\n'
        'not_a_call = "skip_var"\n'
        'other("skip")\n',
        encoding="utf-8",
    )
    assert _extract_python_msgids([str(src)]) == {"Plain", "BoldBit", "multiline", "Kept"}


def test_xdl_paths_filters_to_shipped_dialogs_only(tmp_path: Path) -> None:
    settings_xdl = tmp_path / "build" / "generated" / "Dialogs" / "SettingsDialog.xdl"
    vision_xdl = tmp_path / "build" / "generated" / "Dialogs" / "VisionSettingsDialog.xdl"
    scripting_xdl = tmp_path / "build" / "generated" / "Dialogs" / "scripting.xdl"
    chat_panel_xdl = tmp_path / "build" / "generated" / "Dialogs" / "ChatPanelDialog.xdl"
    chat_panel_lower = tmp_path / "build" / "generated" / "dialogs" / "ChatPanelDialog.xdl"
    handwritten_xdl = tmp_path / "extension" / "Dialogs" / "PythonScriptDialog.xdl"

    for path in (settings_xdl, vision_xdl, scripting_xdl, chat_panel_xdl, chat_panel_lower, handwritten_xdl):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("<dlg/>\n", encoding="utf-8")

    paths = _xdl_paths(root=str(tmp_path))
    assert str(settings_xdl) in paths
    assert str(vision_xdl) in paths
    assert str(handwritten_xdl) in paths
    assert not any("scripting.xdl" in p for p in paths)
    assert not any("ChatPanelDialog.xdl" in p for p in paths)
    assert len(paths) == 3


def test_merge_librepy_yaml_into_pot_includes_menu_titles_without_manifest(tmp_path: Path) -> None:
    pot_path = tmp_path / "librepy.pot"
    _write_pot(set(), str(pot_path))
    added = _merge_librepy_yaml_into_pot(str(pot_path))
    assert added > 0
    msgids = {e.msgid for e in polib.pofile(str(pot_path)) if e.msgid}
    for expected in (
        "Run Python Script...",
        "Edit Python in Cell...",
        "Convert Sheet to Python...",
        "Convert VBA Functions to Python...",
        "Insert LaTeX Math...",
        "Text Analytics...",
        "Settings",
        "OCR settings...",
        "Reset Python Session",
        "Run All",
        "Run From Here",
        "Stop",
        "Report bug...",
    ):
        assert expected in msgids, f"missing menu title {expected!r} in LibrePy pot"
    assert "WriterAgent global settings" not in msgids
