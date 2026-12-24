# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Node-harness tests for backend_cm6.js indentation matching loaded code."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

_EDITOR_DIR = Path(__file__).resolve().parents[2] / "plugin" / "contrib" / "scripting" / "assets" / "editor"
_CM6_BUNDLE_JS = _EDITOR_DIR / "cm6" / "cm6.bundle.js"
_BACKEND_CM6_JS = _EDITOR_DIR / "backend_cm6.js"


def _run_cm6_indent(loads: list[str], action: str) -> str:
    """Create the real CM6 backend, apply *loads* via setValue, run *action* at EOF, return added text."""
    driver = f"""
const fs = require("fs");
const vm = require("vm");
const bundleSrc = fs.readFileSync({json.dumps(str(_CM6_BUNDLE_JS))}, "utf8");
const backendSrc = fs.readFileSync({json.dumps(str(_BACKEND_CM6_JS))}, "utf8");
const loads = {json.dumps(loads)};
const action = {json.dumps(action)};

const win = {{}};
const doc = {{ documentElement: {{ style: {{}} }} }};
const ctx = vm.createContext({{
  window: win,
  document: doc,
  navigator: {{ userAgent: "node", platform: "Linux" }},
  console,
}});
vm.runInContext(bundleSrc, ctx);

const real = ctx.CM6;
let lastView = null;
class Headless {{
  constructor(cfg) {{
    this.state = real.EditorState.create({{ doc: cfg.doc || "", extensions: cfg.extensions || [] }});
    this.dispatch = (...specs) => {{
      this.state = this.state.update(...specs).state;
    }};
    lastView = this;
  }}
  focus() {{}}
}}
Headless.theme = real.EditorView.theme;
Headless.updateListener = real.EditorView.updateListener;

const patched = Object.assign({{}}, real, {{ EditorView: Headless }});
ctx.CM6 = patched;
win.CM6 = patched;

vm.runInContext(backendSrc, ctx);

(async () => {{
  const backend = win.WaEditorBackends.codemirror;
  await backend.create({{}}, {{ value: "" }});
  for (const code of loads) {{
    backend.setValue(code);
  }}
  const before = backend.getValue();
  lastView.dispatch({{ selection: {{ anchor: lastView.state.doc.length }} }});
  if (action === "enter") {{
    const entry = real.defaultKeymap.find((b) => b.key === "Enter");
    entry.run(lastView);
  }} else if (action === "tab") {{
    real.indentWithTab.run(lastView);
  }} else {{
    throw new Error("unknown action: " + action);
  }}
  const after = backend.getValue();
  if (!after.startsWith(before)) {{
    throw new Error("unexpected edit: " + JSON.stringify({{ before, after }}));
  }}
  console.log(JSON.stringify(after.slice(before.length)));
}})();
"""
    proc = subprocess.run(
        ["node", "-e", driver],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout.strip())


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize(
    ("loads", "action", "expected"),
    [
        pytest.param(["if data > 0:\n\tx = 1"], "enter", "\n\t", id="enter_in_tab_code"),
        pytest.param(["if data > 0:\n\tx = 1\n"], "tab", "\t", id="tab_in_tab_code"),
        pytest.param(["if data > 0:\n    x = 1"], "enter", "\n    ", id="enter_in_space_code"),
        pytest.param(["if data > 0:\n    x = 1\n"], "tab", "    ", id="tab_in_space_code"),
        pytest.param(
            ['s = """\n\tq"""\nif data > 0:\n    x = 1'],
            "enter",
            "\n    ",
            id="one_tab_led_line_in_space_code_keeps_spaces",
        ),
        pytest.param(
            ["if data > 0:\n\tx = 1", "if data > 0:\n    x = 1"],
            "enter",
            "\n    ",
            id="space_load_after_tab_load_reverts_to_spaces",
        ),
        pytest.param(
            ["if data > 0:\n\tx = 1", "if data > 0:\n    x = 1\n"],
            "tab",
            "    ",
            id="tab_after_space_load_reverts_to_spaces",
        ),
    ],
)
def test_cm6_indent_follows_loaded_code(loads: list[str], action: str, expected: str) -> None:
    assert _run_cm6_indent(loads, action) == expected
