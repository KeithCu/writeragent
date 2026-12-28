#!/usr/bin/env python3
"""Build the LibreHarper standalone .oxt (Harper grammar Linguistic2 proofreader).

Copies only the plugin files required for offline Harper (see scripts/libreharper_bundle_paths.py).

Usage:
    python3 scripts/build_libreharper_oxt.py
    python3 scripts/build_libreharper_oxt.py --repack
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import shutil
import sys
import xml.etree.ElementTree as ET

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)
_SCRIPTS_DIR = os.path.join(PROJECT_ROOT, "scripts")
if _SCRIPTS_DIR not in sys.path:
    sys.path.append(_SCRIPTS_DIR)

from plugin.version import EXTENSION_VERSION  # noqa: E402
from scripts.build_oxt import (  # noqa: E402
    collect_files,
    remap_path,
    resolve_archive_sources,
    strip_production_code,
    sync_vendor_into_lib,
    verify_bundle_manifest,
    write_oxt_zip,
)
from scripts.libreharper_bundle_paths import (  # noqa: E402
    LIBREHARPER_DOC_INIT,
    LIBREHARPER_PACKAGE_INIT,
    LIBREHARPER_PACKAGE_NAME,
    LIBREHARPER_VENDOR_PACKAGES,
    LIBREHARPER_WRITER_INIT,
    collect_libreharper_plugin_paths,
    is_libreharper_forbidden_chat_ui,
    iter_libreharper_vendor_packages,
    relocate_libreharper_package,
    slim_libreharper_package_inits,
)
from scripts.manifest_registry import patch_description_xml  # noqa: E402
from scripts.plugin_import_graph import missing_module_level_plugin_imports  # noqa: E402

LIBREHARPER_BUNDLE_DIR = "build/bundle-libreharper"
LIBREHARPER_EXTENSION_ID = "org.extension.libreharper"
LIBREHARPER_MANIFEST = "build/generated/_manifest_libreharper.py"

LIBREHARPER_EXTENSION_INCLUDES = [
    "extension-harper/description.xml",
    "extension-harper/META-INF/",
    "extension-harper/registry/",
    "extension/assets/extension_icon.png",
]

REQUIRED_LIBREHARPER_ARCHIVE_PATHS: tuple[str, ...] = (
    "META-INF/manifest.xml",
    "description.xml",
    "registry/org/openoffice/Office/LinguisticLibreHarperGrammar.xcu",
    "libreharper_plugin/writer/locale/harper_proofreader.py",
    "libreharper_plugin/_manifest.py",
    "libreharper_plugin/__init__.py",
    "libreharper_plugin/lib/json_repair/__init__.py",
    "assets/extension_icon.png",
    "libreharper_plugin/writer/__init__.py",
    "libreharper_plugin/doc/__init__.py",
    "libreharper_plugin/framework/client/__init__.py",
)

LIBREHARPER_LOCALES_SOURCE = "locales"
LIBREHARPER_MO_NAME = "writeragent.mo"

FORBIDDEN_LIBREHARPER_ARCHIVE_PATHS: tuple[str, ...] = (
    "libreharper_plugin/chatbot/panel_factory.py",
    "libreharper_plugin/chatbot/__init__.py",
    "Dialogs/ChatPanelDialog.xdl",
    "registry/org/openoffice/Office/UI/Factories.xcu",
    "registry/org/openoffice/Office/UI/Sidebar.xcu",
    "Addons.xcu",
    "Jobs.xcu",
)


class LibreHarperBuildError(Exception):
    """Raised when LibreHarper OXT assembly or validation fails."""


def _libreharper_remap_path(path: str) -> str:
    path = path.replace(os.sep, "/")
    if path.startswith("extension-harper/"):
        return path[len("extension-harper/") :]
    if path.startswith("extension/assets/"):
        return path[len("extension/") :]
    return remap_path(path)


def _ensure_libreharper_manifest(base_dir: str) -> None:
    """Build slim MODULES from extension-harper/module.yaml."""
    import yaml

    from scripts.generate_manifest import generate_manifest_py

    yaml_path = os.path.join(base_dir, "extension-harper", "module.yaml")
    with open(yaml_path, encoding="utf-8") as fh:
        module = yaml.safe_load(fh)
    module.setdefault("name", "doc")
    manifest_out = os.path.join(base_dir, LIBREHARPER_MANIFEST)
    os.makedirs(os.path.dirname(manifest_out), exist_ok=True)
    print("  Generating slim LibreHarper manifest...")
    generate_manifest_py([module], manifest_out)


def validate_libreharper_bundle(bundle_path: str) -> None:
    """Validate that bundle_path contains all required LibreHarper files and no forbidden UI."""
    for rel in REQUIRED_LIBREHARPER_ARCHIVE_PATHS:
        full = os.path.join(bundle_path, rel.replace("/", os.sep))
        if not os.path.isfile(full):
            raise LibreHarperBuildError(f"LibreHarper bundle missing required file: {rel}")

    stub_checks = (
        ("%s/writer/__init__.py" % LIBREHARPER_PACKAGE_NAME, LIBREHARPER_WRITER_INIT),
        ("%s/doc/__init__.py" % LIBREHARPER_PACKAGE_NAME, LIBREHARPER_DOC_INIT),
        ("%s/__init__.py" % LIBREHARPER_PACKAGE_NAME, LIBREHARPER_PACKAGE_INIT),
    )
    for rel, expected in stub_checks:
        full = os.path.join(bundle_path, rel.replace("/", os.sep))
        with open(full, encoding="utf-8") as fh:
            content = fh.read()
        if content != expected:
            raise LibreHarperBuildError(f"LibreHarper stub init mismatch in {rel}")

    for rel in FORBIDDEN_LIBREHARPER_ARCHIVE_PATHS:
        full = os.path.join(bundle_path, rel.replace("/", os.sep))
        if os.path.exists(full):
            raise LibreHarperBuildError(f"LibreHarper bundle contains forbidden file: {rel}")

    if os.path.isdir(os.path.join(bundle_path, "plugin")):
        raise LibreHarperBuildError("LibreHarper bundle still contains a plugin/ package")

    locales_dir = os.path.join(bundle_path, "locales")
    has_mo = os.path.isdir(locales_dir) and any(os.path.isfile(os.path.join(locales_dir, lang, "LC_MESSAGES", LIBREHARPER_MO_NAME)) for lang in os.listdir(locales_dir))
    if not has_mo:
        raise LibreHarperBuildError(f"LibreHarper bundle missing compiled translations (locales/*/LC_MESSAGES/{LIBREHARPER_MO_NAME})")

    manifest_xml = os.path.join(bundle_path, "META-INF", "manifest.xml")
    try:
        tree = ET.parse(manifest_xml)
        root = tree.getroot()
    except Exception as exc:
        raise LibreHarperBuildError(f"Malformed META-INF/manifest.xml: {exc}") from exc

    ns = {"manifest": "http://openoffice.org/2001/manifest"}
    for elem in root.findall(".//manifest:file-entry", ns):
        full_path = elem.attrib.get(f"{{{ns['manifest']}}}full-path")
        if not full_path:
            full_path = elem.attrib.get("manifest:full-path") or elem.attrib.get("full-path")
        if not full_path or full_path in ("/", ""):
            continue
        entry_file = os.path.join(bundle_path, full_path.replace("/", os.sep))
        if not os.path.isfile(entry_file):
            raise LibreHarperBuildError(f"META-INF/manifest.xml entry not in bundle: {full_path}")

    desc_xml = os.path.join(bundle_path, "description.xml")
    try:
        tree = ET.parse(desc_xml)
        d_root = tree.getroot()
    except Exception as exc:
        raise LibreHarperBuildError(f"Malformed description.xml: {exc}") from exc

    id_elem = None
    ver_elem = None
    for el in d_root.iter():
        tag = el.tag.split("}")[-1]
        if tag == "identifier":
            id_elem = el
        elif tag == "version":
            ver_elem = el

    id_val = id_elem.attrib.get("value") if id_elem is not None else None
    if id_val != LIBREHARPER_EXTENSION_ID:
        raise LibreHarperBuildError(
            f"description.xml identifier '{id_val}' != '{LIBREHARPER_EXTENSION_ID}'"
        )
    ver_val = ver_elem.attrib.get("value") if ver_elem is not None else None
    if ver_val != EXTENSION_VERSION:
        raise LibreHarperBuildError(
            f"description.xml version '{ver_val}' != '{EXTENSION_VERSION}'"
        )

    manifest_py = os.path.join(bundle_path, LIBREHARPER_PACKAGE_NAME, "_manifest.py")
    with open(manifest_py, encoding="utf-8") as fh:
        code = fh.read()
    ns_dict: dict[str, object] = {}
    # _manifest.py imports N_ from the staged package, which is not on sys.path
    # during the build the way the source ``plugin`` tree is.
    sys.path.insert(0, bundle_path)
    try:
        exec(code, ns_dict)
    except Exception as exc:
        raise LibreHarperBuildError(
            f"Failed to evaluate {LIBREHARPER_PACKAGE_NAME}/_manifest.py: {exc}"
        ) from exc
    finally:
        if sys.path and sys.path[0] == bundle_path:
            sys.path.pop(0)
        for name in [mod for mod in sys.modules if mod == LIBREHARPER_PACKAGE_NAME or mod.startswith(LIBREHARPER_PACKAGE_NAME + ".")]:
            sys.modules.pop(name, None)

    modules = ns_dict.get("MODULES", [])
    doc_mod = None
    if isinstance(modules, list):
        for m in modules:
            if isinstance(m, dict) and m.get("name") == "doc":
                doc_mod = m
                break
    if doc_mod is None:
        raise LibreHarperBuildError("%s/_manifest.py missing 'doc' module" % LIBREHARPER_PACKAGE_NAME)

    leftovers = _staged_plugin_leftovers(bundle_path)
    if leftovers:
        raise LibreHarperBuildError(
            "LibreHarper bundle still refers to the plugin package:\n  " + "\n  ".join(leftovers)
        )


# Full-match module paths the rewriter is meant to rename. Error messages such as
# "plugin._manifest is missing" stay as written and must not fail this check.
_PLUGIN_MODULE_REF = re.compile(r"^plugin(?:\.\w+)*\.?(?:%s)?$")


def _staged_plugin_leftovers(bundle_path: str) -> list[str]:
    """Return leftover ``plugin`` imports, names, or module strings in the staged tree."""
    leftovers: list[str] = []
    package_root = os.path.join(bundle_path, LIBREHARPER_PACKAGE_NAME)
    lib_root = os.path.join(package_root, "lib")
    for root, dirnames, filenames in os.walk(package_root):
        if os.path.abspath(root) == os.path.abspath(package_root):
            dirnames[:] = [name for name in dirnames if name != "lib"]
        elif os.path.abspath(root).startswith(os.path.abspath(lib_root) + os.sep):
            continue
        for filename in filenames:
            if not filename.endswith(".py"):
                continue
            path = os.path.join(root, filename)
            rel = os.path.relpath(path, bundle_path).replace(os.sep, "/")
            with open(path, encoding="utf-8") as fh:
                source = fh.read()
            try:
                tree = ast.parse(source, filename=rel)
            except SyntaxError as exc:
                raise LibreHarperBuildError(f"LibreHarper staged file does not parse: {rel}: {exc}") from exc
            leftovers.extend(_plugin_refs_in_tree(tree, rel))
    return leftovers


def _plugin_refs_in_tree(tree: ast.AST, rel: str) -> list[str]:
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "plugin" or alias.name.startswith("plugin."):
                    found.append("%s: import %s" % (rel, alias.name))
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == "plugin" or module.startswith("plugin."):
                found.append("%s: from %s import" % (rel, module))
        elif isinstance(node, ast.Name) and node.id == "plugin":
            found.append("%s: name plugin" % rel)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and _PLUGIN_MODULE_REF.fullmatch(node.value):
            found.append("%s: %r" % (rel, node.value))
    return found


def _compile_libreharper_locales(base_dir: str, bundle_path: str, plugin_paths: list[str]) -> int:
    """Write ``locales/<lang>/LC_MESSAGES/writeragent.mo`` holding only the bundle's ``_()`` msgids.

    plugin/framework/i18n.py loads catalogs from ``locales/`` next to the plugin package;
    without them the proofreader's own hints ("Choose a replacement below.") stay English.
    """
    import polib

    from scripts.build_librepy_locales import _extract_python_msgids

    py_files = [os.path.join(base_dir, rel) for rel in plugin_paths if rel.endswith(".py")]
    allow = _extract_python_msgids(py_files)
    source = os.path.join(base_dir, LIBREHARPER_LOCALES_SOURCE)
    if not os.path.isdir(source):
        raise LibreHarperBuildError(f"Missing source locales dir: {source}")

    compiled = 0
    for lang in sorted(os.listdir(source)):
        po_src = os.path.join(source, lang, "LC_MESSAGES", "writeragent.po")
        if not os.path.isfile(po_src):
            continue
        src_po = polib.pofile(po_src)
        out_po = polib.POFile()
        out_po.metadata = dict(src_po.metadata)
        for entry in src_po:
            if entry.msgid in allow:
                out_po.append(entry)
        if not out_po.translated_entries():
            continue
        out_dir = os.path.join(bundle_path, "locales", lang, "LC_MESSAGES")
        os.makedirs(out_dir, exist_ok=True)
        out_po.save_as_mofile(os.path.join(out_dir, LIBREHARPER_MO_NAME))
        compiled += 1
    return compiled


def _preflight_libreharper(base_dir: str, plugin_paths: list[str]) -> None:
    tpl_path = os.path.join(base_dir, "extension-harper", "description.xml.tpl")
    if not os.path.isfile(tpl_path):
        raise LibreHarperBuildError(f"Missing description template: {tpl_path}")

    yaml_path = os.path.join(base_dir, "extension-harper", "module.yaml")
    if not os.path.isfile(yaml_path):
        raise LibreHarperBuildError(f"Missing module specification: {yaml_path}")

    vendor_dir = os.path.join(base_dir, "vendor")
    try:
        iter_libreharper_vendor_packages(vendor_dir)
    except FileNotFoundError as exc:
        raise LibreHarperBuildError(str(exc)) from exc

    for inc in LIBREHARPER_EXTENSION_INCLUDES:
        if inc == "extension-harper/description.xml":
            continue
        full = os.path.join(base_dir, inc)
        if not os.path.exists(full):
            raise LibreHarperBuildError(f"Missing extension include: {inc}")

    for rel in plugin_paths:
        full = os.path.join(base_dir, rel)
        if not os.path.isfile(full):
            raise LibreHarperBuildError(f"Missing allowlist plugin file: {rel}")

    missing_imports = missing_module_level_plugin_imports(base_dir, plugin_paths)
    if missing_imports:
        raise LibreHarperBuildError(
            "LibreHarper bundle missing required plugin imports:\n  " + "\n  ".join(missing_imports)
        )


def assemble_libreharper_bundle(base_dir: str, *, strip: bool = True) -> int:
    bundle_path = os.path.join(base_dir, LIBREHARPER_BUNDLE_DIR)
    if os.path.exists(bundle_path):
        shutil.rmtree(bundle_path)

    try:
        plugin_paths = collect_libreharper_plugin_paths(base_dir)
    except FileNotFoundError as exc:
        raise LibreHarperBuildError(str(exc)) from exc

    _preflight_libreharper(base_dir, plugin_paths)

    _ensure_libreharper_manifest(base_dir)
    patch_description_xml(os.path.join(base_dir, "extension-harper"))

    manifest_src = os.path.join(base_dir, LIBREHARPER_MANIFEST)
    if not os.path.isfile(manifest_src):
        raise LibreHarperBuildError("%s not found after manifest generation" % manifest_src)

    include = list(LIBREHARPER_EXTENSION_INCLUDES)
    include.extend(plugin_paths)

    files = collect_files(base_dir, include, with_tests=False)
    # Harper must not register ChatPanelFactory / WriterAgentDeck / ChatPanel XDL.
    leaked = [
        rel
        for rel in files
        if is_libreharper_forbidden_chat_ui(rel)
        or is_libreharper_forbidden_chat_ui(_libreharper_remap_path(rel))
    ]
    if leaked:
        raise LibreHarperBuildError(
            "LibreHarper bundle must not include WriterAgent ChatPanel UI: %s"
            % ", ".join(leaked)
        )

    sources = resolve_archive_sources(base_dir, files, _libreharper_remap_path)
    count = 0
    for rel, arcname in sources:
        src = rel if os.path.isabs(rel) else os.path.join(base_dir, rel)
        dst = os.path.join(bundle_path, arcname)
        if rel.endswith("/"):
            os.makedirs(dst, exist_ok=True)
        else:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
        count += 1

    shutil.copy2(
        manifest_src,
        os.path.join(bundle_path, "plugin", "_manifest.py"),
    )
    count += 1

    vendor_dir = os.path.join(base_dir, "vendor")
    vendor_count = sync_vendor_into_lib(
        vendor_dir,
        os.path.join(bundle_path, "plugin", "lib"),
        prune_websockets=False,
        only=LIBREHARPER_VENDOR_PACKAGES,
    )
    if vendor_count:
        print(
            "Vendored %d packages into plugin/lib/ (%s)"
            % (vendor_count, ", ".join(sorted(LIBREHARPER_VENDOR_PACKAGES)))
        )

    locale_count = _compile_libreharper_locales(base_dir, bundle_path, plugin_paths)
    if locale_count == 0:
        raise LibreHarperBuildError("No translated locale catalogs for the LibreHarper bundle")
    count += locale_count
    print("  Compiled %d locale catalogs for LibreHarper" % locale_count)

    if strip:
        strip_production_code(bundle_path, dry_run=False)

    slim_libreharper_package_inits(os.path.join(bundle_path, "plugin"))
    print("  Slimmed writer/doc package inits for LibreHarper")

    relocate_libreharper_package(bundle_path)
    print("  Renamed staged package plugin -> %s" % LIBREHARPER_PACKAGE_NAME)

    try:
        verify_bundle_manifest(
            bundle_path, require_addons=False, plugin_package=LIBREHARPER_PACKAGE_NAME
        )
    except RuntimeError as err:
        raise LibreHarperBuildError(str(err)) from err

    validate_libreharper_bundle(bundle_path)

    print(
        "Assembled %d files in %s (%d plugin modules)"
        % (count, LIBREHARPER_BUNDLE_DIR, len(plugin_paths))
    )
    return count


def zip_libreharper_bundle(base_dir: str, output: str) -> int:
    bundle_path = os.path.join(base_dir, LIBREHARPER_BUNDLE_DIR)
    if not os.path.isdir(bundle_path):
        raise LibreHarperBuildError(
            f"{LIBREHARPER_BUNDLE_DIR} not found. Run without --repack first."
        )

    validate_libreharper_bundle(bundle_path)

    try:
        verify_bundle_manifest(
            bundle_path, require_addons=False, plugin_package=LIBREHARPER_PACKAGE_NAME
        )
    except RuntimeError as err:
        raise LibreHarperBuildError(str(err)) from err

    output_path = os.path.join(base_dir, output)
    try:
        count = write_oxt_zip(bundle_path, output_path)
    except RuntimeError as err:
        raise LibreHarperBuildError(str(err)) from err

    print("Created %s with %d files (%s)" % (output, count, LIBREHARPER_EXTENSION_ID))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Build LibreHarper .oxt extension")
    parser.add_argument("--output", default="build/LibreHarper.oxt", help="Output .oxt path")
    parser.add_argument("--repack", action="store_true", help="Only re-zip bundle-libreharper/")
    parser.add_argument("--no-strip", action="store_true", help="Skip production code stripping")
    args = parser.parse_args()

    try:
        if not args.repack:
            assembled = assemble_libreharper_bundle(
                PROJECT_ROOT,
                strip=not args.no_strip,
            )
            if assembled == 0:
                return 1

        return zip_libreharper_bundle(PROJECT_ROOT, args.output)
    except (LibreHarperBuildError, FileNotFoundError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
