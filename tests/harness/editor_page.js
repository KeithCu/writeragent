"use strict";
/**
 * Pretend editor page: real editor_shell.js and scripts_manager.js in a node vm.
 *
 * Driver mode (`node editor_page.js --driver 0|1`) reads a scenario body on stdin
 * and prints the snapshot JSON that test_editor_shell.py expects.
 * Server mode reads one JSON command per line and answers with one JSON line.
 */

const fs = require("fs");
const path = require("path");
const vm = require("vm");
const readline = require("readline");

const REPO = path.resolve(__dirname, "..", "..");
const SHELL_JS = path.join(REPO, "plugin", "contrib", "scripting", "assets", "editor", "editor_shell.js");
const MANAGER_JS = path.join(REPO, "plugin", "contrib", "scripting", "assets", "editor", "scripts_manager.js");

function mkClassList() {
  const set = new Set();
  return {
    add(c) { set.add(c); },
    remove(c) { set.delete(c); },
    contains(c) { return set.has(c); },
    toggle(c, f) {
      if (f === undefined) {
        if (set.has(c)) { set.delete(c); return false; }
        set.add(c); return true;
      }
      if (f) set.add(c); else set.delete(c);
      return !!f;
    },
  };
}

function dispatchListeners(list, ev) {
  let stopped = false;
  ev ||= {};
  ev.stopPropagation ||= () => {};
  ev.stopImmediatePropagation ||= () => { stopped = true; };
  ev.preventDefault ||= () => {};
  for (const item of list.filter((x) => x.cap).concat(list.filter((x) => !x.cap))) {
    item.f(ev);
    if (stopped) break;
  }
}

function applyReplacements(src, replacements) {
  let out = src;
  for (const pair of replacements || []) {
    const oldText = pair[0];
    const newText = pair[1];
    const count = out.split(oldText).length - 1;
    if (count !== 1) {
      throw new Error("replacement " + JSON.stringify(oldText) + " found " + count + " times");
    }
    out = out.replace(oldText, newText);
  }
  return out;
}

function createPage(options) {
  const includeManager = !!options.includeScriptsManager;
  const serverMode = !!options.serverMode;
  const replacements = options.replacements || { shell: [], manager: [] };
  const els = {};
  const sent = [];
  const queue = [];
  const errors = [];
  const replacementsOut = [];
  const pendingCalls = [];
  const waiters = {};
  let callSeq = 0;
  let poll;
  let text = "";
  let onCh;
  let readOnly = false;
  let lastMarkers = null;
  let lastReq = 0;
  let dirtyHint = false;
  let setupRetry = null;

  function el(id) {
    return (els[id] ||= makeEl(id));
  }

  function makeEl(id) {
    const node = {
      id,
      value: "",
      checked: false,
      disabled: false,
      style: {},
      textContent: "",
      title: "",
      innerHTML: "",
      options: [],
      selectedIndex: -1,
      listeners: {},
      classList: mkClassList(),
      dataset: {},
      children: [],
      addEventListener(n, f, cap) { (this.listeners[n] ||= []).push({ f, cap: !!cap }); },
      click() { dispatchListeners(this.listeners.click || [], { type: "click" }); },
      trigger(n, ev) { dispatchListeners(this.listeners[n] || [], ev || { type: n }); },
      setAttribute() {},
      appendChild(child) {
        this.children.push(child);
        if (child && (child.value !== undefined || child.textContent !== undefined)) {
          this.options.push(child);
        }
        if (child && child.children) {
          for (const nested of child.children) this.options.push(nested);
        }
      },
      querySelector(sel) {
        if (sel === "option") {
          return this.options.find((o) => o && o.value) || this.options[0] || null;
        }
        return null;
      },
      focus() {},
      select() {},
    };
    Object.defineProperty(node, "innerHTML", {
      get() { return this._innerHTML || ""; },
      set(v) {
        this._innerHTML = v;
        if (v === "") {
          this.options = [];
          this.children = [];
          this.selectedIndex = -1;
        }
      },
    });
    Object.defineProperty(node, "value", {
      get() { return this._value || ""; },
      set(v) {
        this._value = v == null ? "" : String(v);
        const idx = this.options.findIndex((o) => o && o.value === this._value);
        this.selectedIndex = idx;
      },
    });
    return node;
  }

  function recordReplace(oldText, newText) {
    if (oldText === newText) return;
    replacementsOut.push({ old: oldText, new: newText, unsaved: dirtyHint || (win.waEditorUi && win.waEditorUi.isDirty && win.waEditorUi.isDirty()) });
  }

  function type(v) {
    if (!readOnly) {
      text = v;
      onCh && onCh();
    }
  }

  const backend = {
    create: () => Promise.resolve(),
    onChange(f) { onCh = f; },
    getValue: () => text,
    setValue(v) {
      const old = text;
      text = v;
      if (serverMode) recordReplace(old, text);
      onCh && onCh();
    },
    setReadOnly(on) { readOnly = !!on; },
    setLanguage() {},
    setMarkers(m) { lastMarkers = m; },
    setTheme() {},
    focus() {},
  };

  function apiCall(name, args) {
    if (!serverMode) {
      throw new Error("apiCall in driver mode: " + name);
    }
    const id = ++callSeq;
    pendingCalls.push({ id, name, args });
    return new Promise((resolve, reject) => {
      waiters[id] = { resolve, reject };
    });
  }

  function driverApi() {
    return {
      notify_dirty: (d) => sent.push(d),
      notify_save: () => sent.push("save"),
      notify_save_script: () => sent.push("save_script"),
      notify_run: () => sent.push("run"),
      notify_stop_run: () => sent.push("stop_run"),
      save_script: (name, code, origin, requested, _sid, request) => {
        lastReq = request;
        sent.push({ type: "save_script", name, code, origin, requested: !!requested });
      },
      delete_script: (name, origin, _sid, request) => {
        lastReq = request;
        sent.push({ type: "delete_script", name, origin });
      },
      request_scripts: () => sent.push("request_scripts"),
      select_script: (name) => sent.push({ type: "select_script", name }),
      ask_unsaved: (name) => sent.push({ type: "ask_unsaved", name }),
      poll_messages: () => Promise.resolve(queue.splice(0)),
      notify_cancel: () => sent.push("cancel"),
      is_jedi_available: () => Promise.resolve(true),
    };
  }

  function serverApi() {
    const names = [
      "notify_dirty", "notify_save", "notify_save_script", "notify_run", "notify_stop_run",
      "save_script", "delete_script", "request_scripts", "select_script", "ask_unsaved",
      "poll_messages", "notify_cancel", "is_jedi_available", "get_completions",
    ];
    const api = {};
    for (const name of names) {
      api[name] = (...args) => apiCall(name, args);
    }
    return api;
  }

  const win = {
    WaEditorBackends: { monaco: backend },
    WA_EDITOR_BACKEND: "monaco",
    waShownScript: () => "",
    addEventListener() {},
    confirm: () => true,
    pywebview: { api: serverMode ? serverApi() : driverApi() },
  };

  const docListeners = {};
  const doc = {
    title: "",
    readyState: "complete",
    body: el("body"),
    head: { appendChild(s) { s.onload(); } },
    documentElement: el("root"),
    getElementById: el,
    createElement: (tag) => {
      const child = {
        tag,
        value: "",
        textContent: "",
        disabled: false,
        style: {},
        dataset: {},
        children: [],
        appendChild(nested) { this.children.push(nested); },
      };
      return child;
    },
    addEventListener(n, f, cap) { (docListeners[n] ||= []).push({ f, cap: !!cap }); },
    querySelectorAll: () => [],
    querySelector: () => null,
  };
  win.document = doc;

  const ctx = vm.createContext({
    window: win,
    document: doc,
    confirm: serverMode ? () => true : undefined,
    setTimeout: (f) => { if (!serverMode) return 0; Promise.resolve().then(f); return 0; },
    setInterval: (f, ms) => {
      // editor_shell.js polls every 80 ms; scripts_manager.js retries setup every 100 ms.
      if (ms !== 100) poll = f;
      else setupRetry = f;
      return 0;
    },
    clearInterval: () => {},
    console: {
      log: (...a) => { if (!serverMode) console.log(...a); },
      warn: (...a) => { errors.push(String(a[0])); },
      error: (...a) => { errors.push(String(a[0])); },
    },
    Promise,
  });

  let shellSrc = fs.readFileSync(SHELL_JS, "utf8");
  shellSrc = applyReplacements(shellSrc, replacements.shell);
  vm.runInContext(shellSrc, ctx);
  if (includeManager) {
    let managerSrc = fs.readFileSync(MANAGER_JS, "utf8");
    managerSrc = applyReplacements(managerSrc, replacements.manager);
    vm.runInContext(managerSrc, ctx);
  }
  dispatchListeners(docListeners.DOMContentLoaded || [], { type: "DOMContentLoaded" });

  function snapshot() {
    const ui = win.waEditorUi;
    const select = el("script-select");
    const modal = el("new-script-modal");
    const runBtn = el("btn-run");
    const saveBtn = el("btn-save");
    const closeBtn = el("btn-cancel");
    const newBtn = el("btn-new-script");
    const saveAsBtn = el("btn-save-as");
    const deleteBtn = el("btn-delete-script");
    const container = el("script-manager-container");
    return {
      text,
      unsaved: !!(ui && ui.isDirty && ui.isDirty()),
      locked: !!readOnly,
      script: (win.waShownScript && win.waShownScript()) || "",
      list: select.options.map((o) => o.value).filter(Boolean),
      selectValue: select.value,
      buttons: {
        run: runBtn.textContent,
        save: saveBtn.textContent,
        close: closeBtn.textContent,
        neu: newBtn.textContent,
        saveAs: saveAsBtn.textContent,
        del: deleteBtn.textContent,
      },
      status: el("status").value,
      visible: {
        run: !runBtn.classList.contains("toolbar-hidden"),
        manager: !container.classList.contains("toolbar-hidden"),
        modal: !modal.classList.contains("toolbar-hidden"),
        delete: !deleteBtn.classList.contains("toolbar-hidden"),
      },
      session: ui && ui.sessionId ? ui.sessionId() : "",
      readOnly,
      dirty: !!(ui && ui.isDirty && ui.isDirty()),
      dataDisabled: !!el("data-binding-input").disabled,
      plainDisabled: !!el("chk-plain-text").disabled,
      dataBinding: el("data-binding-input").value,
      runLabel: runBtn.textContent,
      markers: lastMarkers,
    };
  }

  function takeReply() {
    const calls = pendingCalls.splice(0);
    const replaced = replacementsOut.splice(0);
    const pageErrors = errors.splice(0);
    dirtyHint = snapshot().unsaved;
    return { calls, replaced, errors: pageErrors, ...snapshot() };
  }

  async function flush() {
    await Promise.resolve();
    await Promise.resolve();
    await new Promise((r) => setImmediate(r));
    await new Promise((r) => setImmediate(r));
  }

  return {
    els, el, sent, queue, backend, win, ctx, textRef: () => text, setText: (v) => { text = v; },
    onCh: () => onCh, type, pollFn: () => poll, setupRetryFn: () => setupRetry, lastReq: () => lastReq, setLastReq: (v) => { lastReq = v; }, snapshot, takeReply,
    waiters, flush, errors, includeManager, serverMode,
    async deliver(m) { queue.push(m); poll(); await flush(); },
    async deliverBatch(ms) { queue.push(...ms); poll(); await flush(); },
    answer(id, result, error) {
      const waiter = waiters[id];
      if (!waiter) return;
      delete waiters[id];
      if (error) waiter.reject(error);
      else waiter.resolve(result);
    },
  };
}

async function runDriver(includeScriptsManager, scriptBody) {
  const page = createPage({ includeScriptsManager, serverMode: false });
  const tick = () => new Promise((r) => setImmediate(r));
  await tick();
  const snaps = {};
  function snap(name) {
    snaps[name] = {
      text: page.textRef(),
      readOnly: page.snapshot().readOnly,
      dataDisabled: !!page.el("data-binding-input").disabled,
      plainDisabled: !!page.el("chk-plain-text").disabled,
    };
  }
  const sandbox = {
    page, snaps, snap, tick,
    el: page.el,
    type: page.type,
    deliver: page.deliver.bind(page),
    deliverBatch: page.deliverBatch.bind(page),
    sent: page.sent,
    win: page.win,
    backend: page.backend,
    ctx: page.ctx,
    queue: page.queue,
    get text() { return page.textRef(); },
    set text(v) { page.setText(v); },
    get onCh() { return page.onCh(); },
    get poll() { return page.pollFn(); },
    get lastReq() { return page.lastReq(); },
    set lastReq(v) { page.setLastReq(v); },
    get readOnly() { return page.snapshot().readOnly; },
  };
  const fn = new vm.Script("(async () => {\n" + scriptBody + "\n})()");
  const ctx = vm.createContext(sandbox);
  await fn.runInContext(ctx);
  const state = page.snapshot();
  const out = {
    sent: page.sent,
    dirty: state.dirty,
    text: state.text,
    readOnly: state.readOnly,
    dataDisabled: state.dataDisabled,
    plainDisabled: state.plainDisabled,
    dataBinding: state.dataBinding,
    selectValue: state.selectValue,
    runLabel: state.runLabel,
    markers: state.markers,
    snaps,
  };
  process.stdout.write(JSON.stringify(out) + "\n");
}

async function runServer() {
  let page = createPage({ includeScriptsManager: true, serverMode: true, replacements: { shell: [], manager: [] } });
  const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
  for await (const line of rl) {
    if (!line.trim()) continue;
    let cmd;
    try {
      cmd = JSON.parse(line);
    } catch (err) {
      process.stdout.write(JSON.stringify({ errors: [String(err)] }) + "\n");
      continue;
    }
    try {
      if (cmd.cmd === "reset") {
        page = createPage({
          includeScriptsManager: true,
          serverMode: true,
          replacements: cmd.replacements || { shell: [], manager: [] },
        });
        const setupRetry = page.setupRetryFn();
        if (setupRetry) setupRetry();
        await page.flush();
      } else if (cmd.cmd === "type") {
        page.type(cmd.text == null ? "" : String(cmd.text));
        await page.flush();
      } else if (cmd.cmd === "poll") {
        const poll = page.pollFn();
        if (poll) poll();
        const setupRetry = page.setupRetryFn();
        if (setupRetry) setupRetry();
        await page.flush();
      } else if (cmd.cmd === "click") {
        page.el(cmd.id).click();
        await page.flush();
      } else if (cmd.cmd === "choose") {
        const select = page.el("script-select");
        select.value = cmd.name || "";
        select.trigger("change");
        await page.flush();
      } else if (cmd.cmd === "modal") {
        page.el("new-script-name-input").value = cmd.name || "";
        page.el("new-script-attach-check").checked = !!cmd.attach;
        page.el("btn-new-script-create").click();
        await page.flush();
      } else if (cmd.cmd === "answer") {
        page.answer(cmd.id, cmd.result, cmd.error);
        await page.flush();
      } else if (cmd.cmd === "state") {
        const setupRetry = page.setupRetryFn();
        if (setupRetry) setupRetry();
        await page.flush();
      } else {
        throw new Error("unknown command " + cmd.cmd);
      }
      process.stdout.write(JSON.stringify(page.takeReply()) + "\n");
    } catch (err) {
      process.stdout.write(JSON.stringify({ errors: [String(err && err.stack || err)], calls: [], replaced: [] }) + "\n");
    }
  }
}

async function main() {
  if (process.argv[2] === "--driver") {
    const include = process.argv[3] === "1";
    const body = fs.readFileSync(0, "utf8");
    await runDriver(include, body);
    return;
  }
  await runServer();
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
