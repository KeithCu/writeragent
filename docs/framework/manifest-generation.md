# Manifest Generation

This document describes how extension manifests and dialog definitions are generated from module metadata.

## Overview

The build target `make manifest` (`scripts/generate_manifest.py`) scans plugin module declarations and generates the runtime module manifest and dialog files.

For LibrePy (`make manifest-core`), a slim manifest is produced with `--modules core notebook scripting vision writer --skip-writeragent-extension` (only `scripting` and `vision` emit dialog UI; `core`, `notebook`, and `writer` are included for their menu titles).

## Inputs

- **Module declarations:** `plugin/**/module.yaml` for each individual module.
- **Framework configuration:** `plugin/plugin.yaml` (provides framework actions and `main` module).
- **Settings dialog template:** `extension/Dialogs/SettingsDialog.xdl.tpl`.
- **Dialog library catalog template:** `extension/Dialogs/dialog.xlb.tpl`.
- **Extension description template:** `extension/description.xml.tpl`.

## Outputs

- `plugin/_manifest.py`: Runtime module list (`MODULES`), used by `config_schema.py` and bootstrap.
- `build/generated/Dialogs/SettingsDialog.xdl`: Splice of static tabs and auto-generated settings tabs/pages.
- `build/generated/Dialogs/*.xdl`: Standalone dialog definitions (e.g. `VisionSettingsDialog.xdl`).
- `extension/Dialogs/dialog.xlb`: Catalog of dialog IDs updated to include standalone dialogs.
- `extension/description.xml`: Extension description containing current version from `plugin/version.py`.
- `extension/META-INF/manifest.xml`: UNO component registration entries (WriterAgent build only).
- `extension/Addons.xcu` / `extension-core/Addons.xcu`: `en-US` `Title` values patched from `module.yaml` action titles and `menu_titles` (WriterAgent on `make manifest`, LibrePy on `make manifest-core`).

## Settings Tabs and Saved Fields

Settings tabs and saved fields come from `iter_settings_tab_modules` / `iter_settings_field_modules`. Exclusions are `main`, `core`, `config_inline` children, `settings_tab: false`, and `config_dialog`. Field specs are the tab modules plus inline children of those tabs. Standalone dialogs do not use this list.

## Dialog Field Layout and Tooltips

Both SettingsDialog (`scripts/manifest_registry.py`) and standalone `config_dialog` XDLs (`scripts/manifest_xdl.py`) share the same positioning keys (`inline`, `x`, `width`, `label_x`, `label_width`) and the helper-to-tooltip rule (`field_hover_text` in `scripts/manifest_common.py`: an explicit `tooltip` string wins, otherwise `helper` becomes `dlg:help-text` on both the control and its label). A `config_dialog` with a single page gets no tab button, and its controls start where the tab strip was, with the window shorter by the strip's height.

### Standalone `config_dialog` Preview Area

A standalone `config_dialog` can declare `preview: {height: <int>}` paired with `preview` in `buttons` (`validate_modules` enforces that both appear together and `height` is a positive integer). `generate_standalone_config_dialog` adds `preview.height` to the window height and emits page-0 controls (`preview_area`, `sb_preview`, `lbl_preview_status`, and `btn_preview`). It also supports `run` in `buttons` (`btn_run`) independently of `preview`. At runtime, callers pass `preview_job` and/or `run_job` to `ModuleConfigDialog.show(..., preview_job=..., run_job=...)` to handle Preview/Run clicks, status updates, and resize-aware scrolling.

## Open

- `[eng S few]` Catch a stale but non-empty `_manifest.py` in the session fixture `[3657]`.
