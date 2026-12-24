# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Node-harness tests for backend_monaco.js indentation detection on load.

Monaco guesses tabs vs. spaces only when a model is created, and backend_monaco.js creates
its model empty and loads cell code through setValue(). Without re-running
detectIndentation() after setValue(), Enter in tab-indented converted =PY() code inserted
four spaces and Python rejected the mixed-indentation block.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

_BACKEND_MONACO_JS = (
    Path(__file__).resolve().parents[2]
    / "plugin"
    / "contrib"
    / "scripting"
    / "assets"
    / "editor"
    / "backend_monaco.js"
)


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_monaco_set_value_redetects_indentation_after_loading_text() -> None:
    code = "if data > 0:\n\t1\nelse:\n\t0"
    driver = f"""
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync({json.dumps(str(_BACKEND_MONACO_JS))}, "utf8");
const code = {json.dumps(code)};

let text = "";
const detectCalls = [];
const model = {{
  detectIndentation(insertSpaces, tabSize) {{
    detectCalls.push({{ text, insertSpaces, tabSize }});
  }},
}};
const editor = {{
  setValue(v) {{ text = v; }},
  getValue() {{ return text; }},
  getModel() {{ return model; }},
}};
const monaco = {{
  languages: {{
    register() {{}},
    setLanguageConfiguration() {{}},
    setMonarchTokensProvider() {{}},
    registerCompletionItemProvider() {{}},
    CompletionItemKind: {{}},
  }},
  editor: {{
    create(_el, opts) {{
      text = opts.value || "";
      return editor;
    }},
  }},
}};
function req(_deps, cb) {{ cb(); }}
req.config = () => {{}};

const win = {{}};
const ctx = vm.createContext({{ window: win, monaco, require: req, console }});
vm.runInContext(src, ctx);

(async () => {{
  const backend = win.WaEditorBackends.monaco;
  await backend.create({{}}, {{ value: "" }});
  backend.setValue(code);
  console.log(JSON.stringify(detectCalls));
}})();
"""
    proc = subprocess.run(
        ["node", "-e", driver],
        capture_output=True,
        text=True,
        check=True,
    )
    calls = json.loads(proc.stdout.strip())
    assert calls == [{"text": code, "insertSpaces": True, "tabSize": 4}]
