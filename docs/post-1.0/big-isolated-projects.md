# Big isolated projects: candidates

Research notes from 2026-12-21, on `master` at `28960ee`. Candidate 1 was picked the same day and gets its own plan; the others are not scheduled.

**Question.** The Calc formula to Python converter fixes and the `TEXT()` port ([#4745](https://github.com/KeithCu/writeragent/pull/4745)) worked well as long, mostly unattended series. What else in this repo has the same shape?

That shape is:

- **Isolated:** few files, and little contact with code that other work changes at the same time.
- **Checkable:** something outside the repo gives the right answer, so a loop can compare against it and watch a number go up without anyone judging by eye.
- **Big but divisible:** many pull requests, each small enough to squash-merge.
- **Useful** to people who use the product.

**Short answer.** The faster `=PY()` engine comes first.

| # | Candidate | What gives the right answer | Measured today | Size (estimate) |
|---|-----------|-----------------------------|----------------|-----------------|
| 1 | [Faster `=PY()` engine](#1-faster-py-engine) | CPython | 99% the same results; loops run tens to hundreds of times slower than CPython | 8 to 12 PRs |
| 2 | [VBA functions to Python](#2-vba-functions-to-python) | the answer Excel saved, then LibreOffice Basic | 36% of 780 distinct public functions take values and return one | 4 to 7 PRs |
| 3 | [Typed numbers and dates](#3-typed-numbers-and-dates) | live Calc | `VALUE()` agrees on 79% (en-US) and 55% (de-DE) of 288 inputs | 3 to 5 PRs |
| 4 | [Real Word files in Writer](#4-real-word-files-in-writer) | the document before the edit | a strict check flags 15 of 27 files; how many a reader would notice is not known | 10 or more PRs |

All sizes are guesses from the size of the code, not from a plan.

---

## 1. Faster `=PY()` engine

**What it is.** `=PY()`, Run Python Script and the compute service do not run a script with CPython directly. [`local_python_executor.py`](../../plugin/contrib/smolagents/local_python_executor.py) (2,978 lines) walks the script's syntax tree and evaluates each node in Python, which is how the sandbox checks every call and attribute. The project is a second engine that rewrites the tree to put those checks around calls, attribute reads and imports, then compiles it and lets CPython run it.

**Why it is isolated.** The behaviour sits behind one class, `LocalPythonExecutor`. The file last changed on 2026-12-03 ([#4301](https://github.com/KeithCu/writeragent/pull/4301)). Code in `plugin/contrib` takes bug fixes only ([AGENTS.md](../../AGENTS.md)), so the new engine would be its own module under `plugin/scripting/venv/`, with [`venv_sandbox.py`](../../plugin/scripting/venv/venv_sandbox.py) choosing between the two.

**How results are checked.** Run the same script in CPython, the current engine and the new one, and compare value and printed output. The sandbox tests in `tests/scripting/` have to pass on both engines.

**What was measured.**

- *Speed* ([script A](#a-engine-speed)), best of three runs on a 4-core cloud machine; the short ones vary by a quarter from run to run. "Prototype" is the rough compiled version in script A, with a check on every callee and on the result of every attribute read:

  | Script | CPython | Today | Prototype | Today vs prototype |
  |--------|--------:|------:|----------:|-------------------:|
  | sum in a loop, 100,000 steps | 14.4 ms | 299 ms | 9.8 ms | 30x |
  | recursive function, `f(18)` | 0.4 ms | 137 ms | 1.1 ms | 124x |
  | list comprehension, 100,000 items | 4.5 ms | 439 ms | 4.8 ms | 92x |
  | Monte Carlo pi, 50,000 steps | 9.1 ms | 1,366 ms | 53.7 ms | 25x |
  | building strings, 20,000 steps | 5.0 ms | 468 ms | 40.0 ms | 12x |
  | whole-array NumPy, 1,000,000 values | 8.0 ms | 9 ms | 8.0 ms | 1x |

  The Monte Carlo script with 1,000,000 steps stops at the default 10-second timeout (`python_exec_timeout`). CPython needs 0.2 seconds.
- *Same results* ([script B](#b-engine-results-against-cpython)): 14,461 docstring examples from NumPy, SciPy and pandas that run in CPython. The current engine gives the same value and output on 14,317 (99.0%). The other 144 include deliberate refusals (`tempfile`, `to_pickle`), names that are missing (`object`, `slice`, `hex`, `oct`), and later lines of an example whose earlier line failed.
- *Refused syntax is rare in public code.* Decorators, `yield`, `global`, `nonlocal`, `:=`, `match` and `async` are refused before a script runs (`BLOCKED_SYNTAX_LABELS` in [`import_policy.py`](../../plugin/scripting/import_policy.py)). They appear in 0 of 164 HumanEval solutions, 3 of 974 MBPP solutions, 1 of 928 DS-1000 solutions, and 22 of 6,241 code cells from three public data-science books. A compiled engine could allow most of them, but that is a side benefit, not the reason to do it.

**Not measured.** Security. The prototype has no operation limit, no guard on string-based attribute access (`getattr`, `str.format`) and no escape testing. The finished engine will be slower than the prototype.

**Who benefits.** Anyone whose `=PY()` cell or script loops in Python instead of using whole-array NumPy, in WriterAgent, LibrePy and the compute service.

**Main risk.** A hole in the sandbox. Keep the current engine as the default until the new one passes every existing sandbox test plus a set of escape attempts written for it, and as a fallback after that.

## 2. VBA functions to Python

**What it is.** Translate the user-defined functions in a workbook's VBA project (`Function TaxBand(income As Double) …`, called from cells as `=TAXBAND(A1)`) into Python that `=PY()` can call. Only functions that compute a value from their arguments; macros that drive sheets, forms or files stay out.

**Why it is isolated.** Nothing in the tree does this today ([ROADMAP.md](../ROADMAP.md) lists "Macros and VBA compatibility" as a gap), so it is a new package beside [`spreadsheet_import/`](../../plugin/calc/spreadsheet_import/), which would call it for cells that use such a function.

**How results are checked.** LibreOffice Basic runs VBA code under `Option VBASupport 1`. Call the original and the translation with the same arguments and compare.

**What was measured.**

- *The check works* ([script D](#d-vba)): five functions written for the test (`Select Case`, `Split`, banker's rounding, `Format`, optional arguments) gave the expected values in headless LibreOffice 26.8.3, and one was also called from a cell.
- *How many functions qualify* ([script D](#d-vba)). A parser over the same public VBA, with duplicate functions dropped and a function counted as blocked when a function it calls is blocked:

  | Sample | Distinct functions | Take values, return one |
  |--------|-------------------:|------------------------:|
  | Three collections (AllenMattson/VBA, Vitosh/VBA_personal, bluetata/concise-excel-vba) | 780 | 280 (36%) |
  | x-vba/xlib (a library of cell functions) | 390 | 261 (67%) |

  An earlier word search over the same files gave 56% and 84%; those were upper bounds, because they counted duplicates and did not follow calls. The parser figures replace them, and match the count in the VBA-to-Python plan.

**Not measured here.** How often LibreOffice Basic itself differs from Excel (the VBA plan found about 40 of 199 small cases, so the answer Excel saved in the workbook comes first). No public VBA was run in this pass.

**Who benefits.** Workbooks with their own functions where macros are off, which is the default in Collabora Online ([numpy-jailsafe.md](../scripting/numpy-jailsafe.md)). Desktop LibreOffice users can already run these functions by allowing macros.

**Main risk.** Low demand. In one company's 20,893 files, 1.2% call a function of their own from a cell; worth confirming against Collabora customer files.

## 3. Typed numbers and dates

**What it is.** The other half of the `TEXT()` port: reading typed text as Calc does (`"1.234,50 €"`, `"31. Dezember 2025"`, `"1 1/2"`) in the office's locale. In LibreOffice this is `ImpSvNumberInputScan` (`svl/source/numbers/zforfind.cxx`). `VALUE()` here assumes en-US separators and month names. The converter document's [open list](../calc/spreadsheet-to-python-import.md#open) has it as a small follow-up; this does it as one port.

**Why it is isolated.** One new module beside [`number_format.py`](../../plugin/scripting/venv/number_format.py), using the locale data the settings block mostly carries already. `value`, `datevalue`, `timevalue` and `text_to_serial` would call it.

**How results are checked.** `=VALUE(A1)` in live Calc under each locale setting, against `calc.value` on the same text, as for `TEXT()`.

**What was measured** ([script C](#c-value-against-live-calc)). 288 inputs: 58 number forms, 211 dates in several orders and with English, German and French month names, and 19 times. Each locale saw all of them, so many are foreign to it on purpose, and the percentages say nothing about how often each form is typed.

| Locale | Same as Calc | Calc reads it, `VALUE()` does not | `VALUE()` reads it, Calc does not | Different number |
|--------|-------------:|------:|------:|------:|
| en-US | 228 (79%) | 49 | 11 | 0 |
| de-DE | 158 (55%) | 79 | 49 | 2 |
| fr-FR | 183 (64%) | 60 | 36 | 9 |
| ja-JP | 216 (75%) | 31 | 41 | 0 |

The last column is the one that matters most, because nothing shows that it went wrong: in German `"1.234"` is 1234 in Calc and 1.234 here, and in French `"3/5/2024"` is 3 May in Calc and 5 March here. In en-US the gaps are forms such as `(5)`, `5-`, `1 1/2` and `1/2`.

**Not measured.** The other locales, and `DATEVALUE` / `TIMEVALUE` on their own.

**Who benefits.** Converted sheets and scripts that read numbers or dates stored as text, mostly outside the US.

**Main risk.** Small payoff for US users. It is also the smallest of the four, so it fits between bigger ones.

## 4. Real Word files in Writer

**What it is.** Run the read-then-write check in [`tests/writer/roundtrip.py`](../../tests/writer/roundtrip.py) over many public `.docx` files saved by Word, and fix what changes. The present corpus is generated, not saved by Word ([real-document-corpus.md](../writer/real-document-corpus.md)).

**Why it is less isolated.** The fixes land in Writer edit code that other work changes constantly: `surgical_replace.py` had 25 commits and `format_preserving_replace.py` had 23 between December 7 and 21.

**How results are checked.** Read content, write the same content back, and compare a snapshot of the document before and after. No reference document is needed.

**What was measured** ([script E](#e-word-files)). 56 `.docx` files saved by Word, under 400 KB and with at least 8 paragraphs, from the Apache POI and docx4j test data. The run was stopped after 29; two of those failed in the test script itself, which leaves 27.

- 15 of the 27 changed, or failed to write, in at least one of four operations: whole document, one paragraph, header, and one paragraph with Track Changes on.
- Whole-document writes were refused by the product's own guard (`OBJECT_IN_REPLACE_RANGE`) on 14.
- **The 15 overstates the visible damage.** Two files flagged for losing bold or italic were opened again: the visible text kept its look, and only the Asian and complex-script copies of the property had changed.

**Not measured.** How many of the 15 a reader would notice. POI and docx4j files are parser tests, not everyday letters or contracts. The run used stand-ins for `json-repair` and had no `latex2mathml`, `mathml-to-latex`, `isodate`, `snowballstemmer` or `websockets`.

**Who benefits.** Writer users who edit Word documents.

**Main risk.** Breaking Writer for them. Before any fix, the check needs to separate changes a reader can see from ones they cannot.

---

## Looked at and ruled out

| Idea | Why not |
|------|---------|
| Folder search on Word files | Too small. On 182 public `.docx` files, `extract_docx_paragraph_runs` returned 98.6% of the characters in the body. It skips text inside tracked insertions, hyperlinks and fields, because it reads only runs directly under a paragraph, and it does not read headers, footers, notes or comments. One or two PRs. |
| OCR accuracy | Worth doing, but engines and settings already have their own open list in [recognition.md](../images/recognition.md). |
| LaTeX and MathML import | Read only, not tested. Few users, and judging the result needs an eye on the formula. |
| Jupyter notebook import | Read only, not tested. Few users. |
| Converter leftovers (array formulas, readable output, more spreadsheets) | Measured on 188 workbooks: little left to gain. See [what is still worth doing](../calc/spreadsheet-to-python-import.md#what-is-still-worth-doing). |
| Another general cleanup pass | Already running ([excess-complexity-archaeology.md](../framework/excess-complexity-archaeology.md)). |

---

## Rerunning the measurements

Everything ran on Linux with Python 3.13, NumPy 2.5.5, SciPy 1.18.1, pandas 3.1.2 and LibreOffice 26.8.3.1. Save a script anywhere and run it from the repo root with `PYTHONPATH=.`. `$PY` is a Python that has NumPy, SciPy and pandas, and `$LO` is LibreOffice's `program` directory.

### A. Engine speed

`PYTHONPATH=. $PY speed.py`

```python
import ast, time, types
from plugin.contrib.smolagents import local_python_executor as lpe
from plugin.scripting.sandbox import build_sandbox_policy
from plugin.scripting.venv.venv_sandbox import _new_executor

POLICY = build_sandbox_policy(network=False, files=False, os_=False, extra=())
PLAIN = (int, float, str, bool, list, dict, tuple, type(None), types.BuiltinMethodType)
checked = {}

def g_call(f):  # each function object is checked once
    if checked.get(id(f)) is not f:
        lpe._check_dangerous_value(f, [])
        if type(f) in (types.FunctionType, type):
            checked[id(f)] = f
    return f

def g_attr(obj, name):
    value = getattr(obj, name)
    if type(value) not in PLAIN:
        lpe._check_dangerous_value(value, [])
    return value

class Guard(ast.NodeTransformer):
    def visit_Call(self, node):
        self.generic_visit(node)
        node.func = ast.Call(ast.Name("g_call", ast.Load()), [node.func], [])
        return node
    def visit_Attribute(self, node):
        self.generic_visit(node)
        if not isinstance(node.ctx, ast.Load):
            return node
        return ast.Call(ast.Name("g_attr", ast.Load()), [node.value, ast.Constant(node.attr)], [])

def prototype(code):
    tree = ast.fix_missing_locations(Guard().visit(ast.parse(code)))
    exec(compile(tree, "script", "exec"), {"g_call": g_call, "g_attr": g_attr})

SCRIPTS = {
    "loop sum": "t=0\nfor i in range(100000):\n    t+=i*i%7\n",
    "recursion": "def f(n):\n    return n if n<2 else f(n-1)+f(n-2)\nr=f(18)\n",
    "comprehension": "r=[x*x+1 for x in range(100000) if x%3==0]\n",
    "monte carlo": "import random\nrandom.seed(1)\nh=0\nfor _ in range(50000):\n    x=random.random();y=random.random()\n    if x*x+y*y<=1: h+=1\nr=4*h/50000\n",
    "strings": "w=[]\nfor i in range(20000):\n    w.append(str(i).zfill(6).upper())\nr=','.join(w)[:20]\n",
    "numpy": "import numpy as np\na=np.arange(1000000.)\nr=float((a*2+1).sum())\n",
}

def best(run):
    times = []
    for _ in range(3):
        start = time.perf_counter(); run(); times.append(time.perf_counter() - start)
    return min(times) * 1000

for name, code in SCRIPTS.items():
    native = compile(code, "script", "exec")
    c, w, p = best(lambda: exec(native, {})), best(lambda: _new_executor(POLICY)(code)), best(lambda: prototype(code))
    print(f"{name:14} CPython {c:7.1f} ms  today {w:7.1f} ms  prototype {p:7.1f} ms")
```

### B. Engine results against CPython

`PYTHONPATH=/path/to/writeragent $PY examples.py numpy` (then `pandas`, `scipy.stats`, `scipy.linalg`, `scipy.optimize`, `scipy.signal`, `scipy.interpolate`, `numpy.linalg`). Run it from an empty folder with `PYTHONPATH` set to the repo, because a few pandas examples write files. It stops after 50 seconds per module, so `scipy.stats` is not complete.

```python
import contextlib, doctest, importlib, inspect, io, re, signal, sys, time, types, warnings
from collections import Counter
import numpy as np, pandas as pd
from plugin.scripting.sandbox import (SANDBOX_BLOCKED_MODULES, SANDBOX_EXTRA_MODULES,
    build_sandbox_policy, policy_allowlist, policy_blocked_imports)
from plugin.scripting.venv.venv_sandbox import _new_executor

warnings.simplefilter("ignore")
POLICY = build_sandbox_policy(network=False, files=False, os_=False, extra=())
SANDBOX_BLOCKED_MODULES.set(frozenset(policy_blocked_imports(POLICY)))
SANDBOX_EXTRA_MODULES.set(frozenset(policy_allowlist(POLICY)))
# Plots, files and interactive calls are left out.
SKIP = re.compile(r"plt|savefig|show\(|open\(|input\(|to_csv|to_excel|to_sql|read_|memmap|tofile|fromfile|np\.save|os\.|exit")

class Timeout(BaseException): pass
def on_alarm(*_): raise Timeout
signal.signal(signal.SIGALRM, on_alarm)

def text(value): return re.sub(r"0x[0-9a-f]+", "0x", repr(value))
def is_expr(src):
    try: compile(src, "x", "eval"); return True
    except SyntaxError: return False

def cpython(examples):
    ns, out = {"__name__": "__main__", "np": np, "pd": pd}, []
    np.random.seed(0)
    for src in examples:
        printed = io.StringIO()
        try:
            with contextlib.redirect_stdout(printed):
                value = text(eval(src, ns)) if is_expr(src) else exec(src, ns) or ""
            out.append(("ok", value, printed.getvalue().strip()))
        except Exception as e: out.append(("error", type(e).__name__, ""))
    return out

def engine(examples):
    ex, out = _new_executor(POLICY), []
    ex.timeout_seconds = None
    ex.send_variables({"np": np, "pd": pd})
    np.random.seed(0)
    for src in examples:
        try:
            r = ex(src)
            out.append(("ok", text(r.output) if is_expr(src) else "", re.sub(r"^Execution logs:\n", "", r.logs or "").strip()))
        except Timeout: raise
        except BaseException as e: out.append(("error", str(e), ""))
    return out

def docstrings(module):
    seen = set()
    for name in dir(module):
        obj = getattr(module, name)
        if name.startswith("_") or isinstance(obj, types.ModuleType) or not callable(obj): continue
        members = [getattr(obj, k, None) for k in dir(obj) if not k.startswith("_")] if inspect.isclass(obj) else []
        for item in [obj, *members]:
            doc = inspect.getdoc(item) if item is not None else None
            if doc and ">>>" in doc and doc not in seen:
                seen.add(doc)
                try: found = doctest.DocTestParser().get_examples(doc)
                except ValueError: continue
                yield [e.source for e in found if not SKIP.search(e.source)]

counts, start = Counter(), time.time()
for examples in docstrings(importlib.import_module(sys.argv[1])):
    if time.time() - start > 50: break
    try:
        signal.alarm(4); first, second = cpython(examples), cpython(examples)
        signal.alarm(6); ours = engine(examples)
    except Timeout: counts["timed out"] += 1; continue
    finally: signal.alarm(0)
    for a, b, c in zip(first, second, ours):
        counts["not repeatable" if a != b else "fails in CPython" if a[0] == "error" else "same" if a == c else "different"] += 1
print(sys.argv[1], dict(counts))
```

### C. VALUE() against live Calc

`$LO/python value_calc.py de-DE inputs.json calc.json`, then `PYTHONPATH=. $PY value_compare.py calc.json`. `inputs.json` is a JSON list of strings.

```python
import json, os, subprocess, sys, tempfile, time
import uno
from com.sun.star.beans import PropertyValue

locale, inputs, output = sys.argv[1:4]
profile, pipe = tempfile.mkdtemp(), f"value{os.getpid()}"
os.makedirs(f"{profile}/user")
with open(f"{profile}/user/registrymodifications.xcu", "w") as f:
    f.write('<?xml version="1.0" encoding="UTF-8"?><oor:items xmlns:oor="http://openoffice.org/2001/registry">'
            '<item oor:path="/org.openoffice.Setup/L10N"><prop oor:name="ooSetupSystemLocale" oor:op="fuse">'
            f'<value>{locale}</value></prop></item></oor:items>')
soffice = os.path.join(os.path.dirname(os.path.abspath(uno.__file__)), "soffice")
subprocess.Popen([soffice, "--headless", "--norestore", f"-env:UserInstallation=file://{profile}", f"--accept=pipe,name={pipe};urp;"])
local = uno.getComponentContext()
resolver = local.ServiceManager.createInstanceWithContext("com.sun.star.bridge.UnoUrlResolver", local)
for _ in range(60):
    try: ctx = resolver.resolve(f"uno:pipe,name={pipe};urp;StarOffice.ComponentContext"); break
    except Exception: time.sleep(0.5)
desktop = ctx.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
hidden = PropertyValue(); hidden.Name, hidden.Value = "Hidden", True
doc = desktop.loadComponentFromURL("private:factory/scalc", "_blank", 0, (hidden,))
sheet, texts = doc.Sheets.getByIndex(0), json.load(open(inputs))
last = len(texts) - 1
sheet.getCellRangeByPosition(0, 0, 0, last).setDataArray(tuple((t,) for t in texts))
sheet.getCellRangeByPosition(1, 0, 1, last).setFormulaArray(tuple((f"=VALUE(A{i + 1})",) for i in range(len(texts))))
doc.calculateAll()
cells = [sheet.getCellByPosition(1, i) for i in range(len(texts))]
json.dump([[t, None if c.getError() else c.Value] for t, c in zip(texts, cells)], open(output, "w"))
doc.close(True)
try: desktop.terminate()
except Exception: pass
```

```python
import json, math, sys
from collections import Counter
from plugin.scripting.venv.calc_functions_t_z import value

counts = Counter()
for text, calc in json.load(open(sys.argv[1])):
    ours = float(value(text))
    if math.isnan(ours): kind = "same" if calc is None else "only Calc reads it"
    elif calc is None: kind = "only we read it"
    else: kind = "same" if math.isclose(ours, calc, rel_tol=1e-9, abs_tol=1e-9) else "different number"
    counts[kind] += 1
    if kind != "same": print(f"{kind}: {text!r} Calc {calc} ours {ours}")
print(dict(counts))
```

### D. VBA

The share counts distinct functions with a parser: a `Function … End Function` that only takes values and returns one, following calls so a function is blocked when a function it calls is blocked. A function is blocked when it touches Excel itself (a range, sheet, workbook, the application, files, dialogs or external objects). An earlier, rougher pass used a word search for those names; it over-counted, and the VBA-to-Python plan has the parser method in full.

To run VBA in headless LibreOffice, open a hidden Calc document with `MacroExecutionMode=4`, then (`doc` is that document):

```python
code = '''Option VBASupport 1
Function TaxBand(income As Double) As Double
  Select Case income
    Case Is < 10000: TaxBand = 0
    Case 10000 To 50000: TaxBand = (income - 10000) * 0.2
    Case Else: TaxBand = 8000 + (income - 50000) * 0.4
  End Select
End Function
'''
if not doc.BasicLibraries.hasByName("Standard"):
    doc.BasicLibraries.createLibrary("Standard")
doc.BasicLibraries.getByName("Standard").insertByName("Module1", code)
script = doc.getScriptProvider().getScript("vnd.sun.star.script:Standard.Module1.TaxBand?language=Basic&location=document")
assert script.invoke((62000.0,), (), ())[0] == 12800.0
cell = doc.Sheets.getByIndex(0).getCellRangeByName("A1")
cell.Formula = "=TAXBAND(62000)"
assert cell.Value == 12800.0
```

### E. Word files

A throwaway `@native_test` for `plugin.testing_runner`, with `DOCX_DIR` set to a folder of `.docx` files:

```python
import os, shutil, tempfile
from pathlib import Path
from plugin.testing_runner import native_test
from tests.writer.roundtrip import assert_roundtrip
from tests.writer.test_corpus_uno import _opened

@native_test(timeout=1500)
def test_word_files_uno(ctx):
    for source in sorted(Path(os.environ["DOCX_DIR"]).glob("*.docx")):
        for op, record in (("full", False), ("search", False), ("header", False), ("search", True)):
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
                copy, guard = Path(folder) / "in.docx", []
                shutil.copyfile(source, copy)
                try:
                    with _opened(ctx, copy) as doc:
                        writes = assert_roundtrip(ctx, doc, op, guard_out=guard, record=record)
                    result = "same" if writes else f"not written {guard}"
                except Exception as e:
                    result = f"{type(e).__name__}: {str(e)[:300]}"
            print(source.name, op, "recorded" if record else "", result, flush=True)
```

## Open

- `[idea L few]` Compile `=PY()` scripts with sandbox checks instead of walking the syntax tree, with the current engine as the fallback; loops run 12 to 124 times faster in a rough prototype. (§ 1. Faster `=PY()` engine)
- `[idea L few]` Translate the VBA functions a workbook calls from cells into Python, checked against LibreOffice Basic; count such workbooks first. (§ 2. VBA functions to Python)
- `[idea M few]` Port `ImpSvNumberInputScan` so `VALUE`, `DATEVALUE` and text-to-number conversion read typed text in the office's locale. (§ 3. Typed numbers and dates)
- `[idea L many]` Run the read-then-write check over public Word-saved `.docx` files, after teaching it to tell visible changes from invisible ones. (§ 4. Real Word files in Writer)
- `[fidelity S many]` Index text inside tracked insertions, hyperlinks and fields, and headers, footers, notes and comments, of `.docx` files for folder search. (§ Looked at and ruled out)
