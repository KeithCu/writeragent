"""Hermetic LibrePy OXT surface contract: required/forbidden remapped archive entries."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.build_librepy_oxt import (  # noqa: E402
    _FORBIDDEN_RUNTIME,
    _FORBIDDEN_UI,
    _REQUIRED_RUNTIME,
    _REQUIRED_UI,
    BuildError,
    iter_librepy_archive_entries,
    stage_librepy_plugin_tree,
    verify_librepy_archive,
)


def test_archive_entries_match_required_and_exclude_forbidden():
    entries = set(iter_librepy_archive_entries(str(_REPO_ROOT)))
    missing = [path for path in _REQUIRED_RUNTIME + _REQUIRED_UI if path not in entries]
    leaked = [path for path in _FORBIDDEN_RUNTIME + _FORBIDDEN_UI if path in entries]
    leaked.extend(
        path for path in entries if path.startswith(("plugin/embeddings/", "plugin/mcp_server/", "plugin/mcp_client/"))
    )
    assert missing == []
    assert leaked == []


def test_plugin_stage_is_deterministic(tmp_path: Path):
    first = tmp_path / "a"
    second = tmp_path / "b"
    stage_librepy_plugin_tree(str(_REPO_ROOT), str(first))
    stage_librepy_plugin_tree(str(_REPO_ROOT), str(second))

    def _rel_files(root: Path) -> set[str]:
        return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}

    assert _rel_files(first) == _rel_files(second)
    assert "plugin/calc/python/workbook_lifecycle.py" in _rel_files(first)
    assert "plugin/contrib/compiled_python_executor/LICENSE" in _rel_files(first)
    assert "plugin/main.py" not in _rel_files(first)


def _create_synthetic_zip(
    zip_path: Path,
    *,
    omit_metadata: bool = False,
    extra_entries: dict[str, str] | None = None,
    description_version: str | None = None,
    manifest_entries: list[str] | None = None,
) -> None:
    import zipfile
    from plugin.version import EXTENSION_VERSION

    version = description_version or EXTENSION_VERSION
    manifest_fps = manifest_entries if manifest_entries is not None else ["plugin/main_core.py"]

    manifest_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<manifest:manifest xmlns:manifest="http://openoffice.org/2001/manifest">\n'
        + "".join(
            '  <manifest:file-entry manifest:media-type="text/plain" manifest:full-path="%s" />\n' % fp
            for fp in manifest_fps
        )
        + "</manifest:manifest>\n"
    )

    desc_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<description xmlns="http://openoffice.org/extensions/description/2006">\n'
        '  <version value="%s"/>\n'
        "</description>\n" % version
    )

    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("plugin/_manifest.py", "#\n")
        zf.writestr("plugin/lib/isodate/__init__.py", "#\n")
        zf.writestr("plugin/lib/json_repair/__init__.py", "#\n")
        zf.writestr("plugin/lib/latex2mathml/__init__.py", "#\n")
        zf.writestr("plugin/lib/mathml_to_latex/__init__.py", "#\n")
        if not omit_metadata:
            zf.writestr("plugin/lib/latex2mathml-3.81.0.dist-info/METADATA", "Name: latex2mathml\n")

        for req in _REQUIRED_RUNTIME:
            zf.writestr(req, "#\n")
        for req in _REQUIRED_UI:
            zf.writestr(req, "<dlg/>\n")

        zf.writestr("META-INF/manifest.xml", manifest_xml)
        zf.writestr("description.xml", desc_xml)

        if extra_entries:
            for arcname, data in extra_entries.items():
                zf.writestr(arcname, data)


def test_verify_librepy_archive_valid(tmp_path: Path):
    zip_path = tmp_path / "valid.oxt"
    _create_synthetic_zip(zip_path)
    verify_librepy_archive(str(zip_path), with_tests=False)


@pytest.mark.parametrize(
    "forbidden",
    [
        pytest.param(_FORBIDDEN_RUNTIME[0], id="forbidden_runtime"),
        pytest.param(_FORBIDDEN_UI[0], id="forbidden_ui"),
        pytest.param("plugin/mcp_server/x.py", id="forbidden_mcp_server_tree"),
        pytest.param("plugin/mcp_client/x.py", id="forbidden_mcp_client_tree"),
    ],
)
def test_verify_librepy_archive_rejects_forbidden_entries(tmp_path: Path, forbidden: str):
    zip_path = tmp_path / "forbidden.oxt"
    _create_synthetic_zip(zip_path, extra_entries={forbidden: "#\n"})
    with pytest.raises(BuildError, match="forbidden"):
        verify_librepy_archive(str(zip_path), with_tests=False)


def test_verify_librepy_archive_missing_metadata(tmp_path: Path):
    zip_path = tmp_path / "missing_meta.oxt"
    _create_synthetic_zip(zip_path, omit_metadata=True)
    with pytest.raises(BuildError, match="METADATA"):
        verify_librepy_archive(str(zip_path), with_tests=False)


def test_verify_librepy_archive_tests_entry_forbidden_in_release(tmp_path: Path):
    zip_path = tmp_path / "has_test.oxt"
    _create_synthetic_zip(zip_path, extra_entries={"tests/test_foo.py": "#\n"})
    with pytest.raises(BuildError, match="test entry"):
        verify_librepy_archive(str(zip_path), with_tests=False)
    # with_tests=True skips the test check
    verify_librepy_archive(str(zip_path), with_tests=True)


def test_verify_librepy_archive_missing_manifest_entry(tmp_path: Path):
    zip_path = tmp_path / "missing_manifest_entry.oxt"
    _create_synthetic_zip(zip_path, manifest_entries=["plugin/main_core.py", "absent_file.py"])
    with pytest.raises(BuildError, match="manifest.xml entry not in archive"):
        verify_librepy_archive(str(zip_path), with_tests=False)


def test_verify_librepy_archive_wrong_description_version(tmp_path: Path):
    zip_path = tmp_path / "wrong_ver.oxt"
    _create_synthetic_zip(zip_path, description_version="0.0.1")
    with pytest.raises(BuildError, match="description.xml version"):
        verify_librepy_archive(str(zip_path), with_tests=False)


def test_verify_librepy_archive_matches_version_not_platform_version(tmp_path: Path):
    import zipfile
    from plugin.version import EXTENSION_VERSION

    zip_path = tmp_path / "platform_ver.oxt"
    _create_synthetic_zip(zip_path)
    # Synthetic zip with platform-version tag preceding version
    desc_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<description xmlns="http://openoffice.org/extensions/description/2006">\n'
        '  <platform-version value="99.0"/>\n'
        f'  <version value="{EXTENSION_VERSION}"/>\n'
        "</description>\n"
    )
    # Re-write zip with updated description.xml
    entries = {}
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            entries[info.filename] = zf.read(info.filename)
    entries["description.xml"] = desc_xml.encode("utf-8")
    with zipfile.ZipFile(zip_path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)

    verify_librepy_archive(str(zip_path), with_tests=False)

    # Flipped case: matching platform-version must not mask a wrong extension version.
    entries["description.xml"] = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<description xmlns="http://openoffice.org/extensions/description/2006">\n'
        f'  <platform-version value="{EXTENSION_VERSION}"/>\n'
        '  <version value="0.0.1"/>\n'
        "</description>\n"
    ).encode("utf-8")
    with zipfile.ZipFile(zip_path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    with pytest.raises(BuildError, match="description.xml version"):
        verify_librepy_archive(str(zip_path), with_tests=False)


def test_missing_generated_settings_dialog_fails_assembly(monkeypatch, tmp_path: Path):
    from scripts.build_librepy_oxt import BuildError, assemble_librepy_bundle

    monkeypatch.setattr("scripts.build_librepy_oxt._ensure_librepy_manifest", lambda base_dir: None)
    monkeypatch.setattr("scripts.build_librepy_oxt.patch_description_xml", lambda dest: None)

    real_isfile = os.path.isfile

    def fake_isfile(path: str) -> bool:
        if "SettingsDialog.xdl" in path:
            return False
        # rdb/manifest are build outputs checked before dialogs; fake them so the SettingsDialog check is reached on a clean checkout.
        if path.endswith(("XPythonFunction.rdb", "_manifest_librepy.py")):
            return True
        return real_isfile(path)

    monkeypatch.setattr("os.path.isfile", fake_isfile)
    with pytest.raises(BuildError, match="SettingsDialog.xdl"):
        assemble_librepy_bundle(str(_REPO_ROOT), bundle_dir=str(tmp_path / "bundle"))
