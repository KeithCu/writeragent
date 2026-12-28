// =========================================================================================
// WARNING: PARITY INVARIANT WITH NATIVE PYTHON IMPLEMENTATION
// If you modify script actions, dropdown logic, templates, or origin handling in this file,
// you MUST also update the corresponding Python / XDL native implementations:
//   - Python Controller & Listeners: plugin/scripting/python_runner_ui.py
//   - Document Scripts & Data:      plugin/scripting/document_scripts.py
//   - Localized Strings Catalog:    plugin/scripting/editor_ui_strings.py
//   - Native Dialog Layout:         extension/Dialogs/PythonScriptDialog.xdl
//   - Native New Script Dialog:     extension/Dialogs/NewScriptDialog.xdl
// =========================================================================================

(function() {
  "use strict";

  var scriptSections = [];
  var scriptIndex = {};
  var currentSelectedName = "";
  var currentOrigin = "user";
  var selectedScriptName = "";
  var pendingDelete = null;
  var currentMode = "";
  var syncDropdownOnly = false;
  var documentAvailable = false;
  var documentReadonly = false;
  var documentStale = false;
  var initialRequested = false;
  // The interceptor sees load before editor_shell.js stores the id, so keep it here.
  var pageSessionId = "";
  var requestSeq = 0;
  // Last save_script for the current buffer: { request, code }. The host answers with
  // scripts_list carrying reply_to, so the shell's own "saved" handler never clears dirty.
  var pendingSave = null;
  // Pending action held while the host asks Save / Don't save / Cancel,
  // then while a Yes save is in flight: { type: "switch", name: string } or { type: "new" }.
  var pendingUnsavedAction = null;
  var runPendingAfterSave = false;
  // New in flight; key is the list key being created, and from/text are the script and text shown when Create was clicked.
  var pendingNew = null;
  // Save As in flight; name/origin are the script shown before submit, and key is the target list key.
  var saveAsFrom = null;

  function nextRequest() {
    requestSeq += 1;
    return requestSeq;
  }

  function uiApi() {
    return window.waEditorUi || null;
  }

  function currentSessionId() {
    if (pageSessionId) {
      return pageSessionId;
    }
    var api = uiApi();
    if (api && api.sessionId) {
      // The shell polls the first load before setupInterception wraps poll_messages.
      return api.sessionId() || "";
    }
    return "";
  }

  function forgetRunSnapshot() {
    var api = uiApi();
    if (api && api.forgetRunSnapshot) {
      api.forgetRunSnapshot();
    }
  }

  function t(key, fallback) {
    var api = uiApi();
    if (api && api.t) {
      return api.t(key, fallback);
    }
    return fallback;
  }

  function fmt(key) {
    var api = uiApi();
    var args = arguments;
    if (api && api.fmt) {
      return api.fmt.apply(api, args);
    }
    var template = t(key, "");
    return template.replace(/\{(\d+)\}/g, function (_, index) {
      var argIndex = parseInt(index, 10) + 1;
      return args[argIndex] !== undefined ? args[argIndex] : "";
    });
  }

  function setStatus(text, kind) {
    var api = uiApi();
    if (api && api.setStatus) {
      api.setStatus(text, kind);
      return;
    }
    var el = document.getElementById("status");
    if (el) {
      el.value = "Status: " + text;
      el.classList.remove("status-ok", "status-error");
      if (kind === "ok") el.classList.add("status-ok");
      if (kind === "error") el.classList.add("status-error");
    }
  }

  function setEditorValueClean(code) {
    if (!window.editor) return;
    var api = uiApi();
    if (api && api.setSuppressDirty) {
      api.setSuppressDirty(true);
    }
    window.editor.setValue(code);
    if (api && api.setSuppressDirty) {
      api.setSuppressDirty(false);
    }
    if (api && api.markDirty) {
      api.markDirty(false);
    }
  }

  // WARNING: If you change this starter template, also update starter_code in:
  // plugin/scripting/python_runner_ui.py (_on_new)
  var NEW_SCRIPT_TEMPLATE = '# A simple script\nresult = "Hello from Python!"\n';

  function applyScriptManagerChrome() {
    var btnNew = document.getElementById("btn-new-script");
    if (btnNew) {
      btnNew.textContent = t("new_label", "New");
      btnNew.title = t("new_script_title", "New Python Script");
    }

    var scriptLabel = document.querySelector('label[for="script-select"]');
    if (scriptLabel) {
      scriptLabel.textContent = t("script_label", "Script:");
    }

    var saveAsBtn = document.getElementById("btn-save-as");
    if (saveAsBtn) {
      saveAsBtn.textContent = t("save_as_label", "Save As...");
    }

    var deleteBtn = getDeleteBtn();
    if (deleteBtn) {
      deleteBtn.textContent = t("delete_label", "Delete");
    }

    var modalTitle = document.getElementById("new-script-modal-title");
    if (modalTitle) {
      modalTitle.textContent = t("new_script_title", "New Python Script");
    }
    var nameLabel = document.getElementById("new-script-name-label");
    if (nameLabel) {
      nameLabel.textContent = t("script_name_label", "Script name:");
    }
    attachCheckboxLabel();
    var btnCreate = document.getElementById("btn-new-script-create");
    if (btnCreate) {
      btnCreate.textContent = t("create_label", "Create");
    }
    var btnCancelModal = document.getElementById("btn-new-script-cancel");
    if (btnCancelModal) {
      btnCancelModal.textContent = t("cancel_label", "Cancel");
    }
  }

  function attachCheckboxLabel() {
    var attachLabel = document.getElementById("new-script-attach-label");
    var attachCheck = document.getElementById("new-script-attach-check");
    var text;
    if (!documentAvailable) {
      text = t("attach_unavailable_no_document", "Attach to this document (no document is open)");
    } else if (documentStale) {
      text = t("attach_unavailable_stale", "Attach to this document (this document changed)");
    } else if (documentReadonly) {
      text = t("attach_unavailable_readonly", "Attach to this document (this document is read-only)");
    } else {
      text = t("attach_to_document_label", "Attach to this document");
    }
    if (attachLabel) {
      attachLabel.textContent = text;
    }
    if (attachCheck) {
      attachCheck.title = text;
    }
  }

  function getSelectEl() {
    return document.getElementById("script-select");
  }

  function getDeleteBtn() {
    return document.getElementById("btn-delete-script");
  }

  function getManagerContainer() {
    return document.getElementById("script-manager-container");
  }

  function rebuildScriptIndex(sections) {
    scriptIndex = {};
    scriptSections = sections || [];
    for (var s = 0; s < scriptSections.length; s++) {
      var section = scriptSections[s];
      var scripts = section.scripts || {};
      var names = Object.keys(scripts);
      for (var i = 0; i < names.length; i++) {
        var name = names[i];
        scriptIndex[name] = { code: scripts[name], origin: section.id || "user" };
      }
    }
  }

  function legacyScriptsToSections(scripts) {
    return [{ id: "user", title: t("my_scripts_fallback", "My Scripts"), scripts: scripts || {} }];
  }

  function applyScriptsList(msg) {
    if (msg.load_follows) {
      pendingSave = null;
      pendingUnsavedAction = null;
      runPendingAfterSave = false;
      pendingNew = null;
      return;
    }
    var shown = currentSelectedName;
    var replyTo = msg.reply_to;
    var savedCode = null;
    var deferredAction = null;
    if (pendingSave !== null && replyTo === pendingSave.request) {
      savedCode = pendingSave.code;
      pendingSave = null;
      if (runPendingAfterSave) {
        deferredAction = pendingUnsavedAction;
        runPendingAfterSave = false;
        pendingUnsavedAction = null;
      }
    }
    if (savedCode !== null && !msg.status_error_text && window.editor) {
      // Clear only when the buffer still matches what was saved; an edit
      // typed while the save was in flight stays dirty.
      var api = uiApi();
      if (api && api.markDirty && window.editor.getValue() === savedCode) {
        api.markDirty(false);
      }
    }
    if (msg.sections && msg.sections.length) {
      rebuildScriptIndex(msg.sections);
    } else if (msg.scripts) {
      rebuildScriptIndex(legacyScriptsToSections(msg.scripts));
    }
    if (typeof msg.selected_script_name === "string") {
      selectedScriptName = msg.selected_script_name;
    }
    documentAvailable = !!msg.document_available;
    documentReadonly = !!msg.document_readonly;
    documentStale = !!msg.document_stale;
    // Only the reply with the Save As number ends the wait, because an earlier save's list does not have the new name yet.
    if (saveAsFrom !== null && replyTo === saveAsFrom.request) {
      if (msg.status_error_text && currentSelectedName === saveAsFrom.key) {
        currentSelectedName = saveAsFrom.name;
        currentOrigin = saveAsFrom.origin;
      }
      saveAsFrom = null;
    }
    // A read-only fallback stores the raw My Scripts name, but the [Doc] row
    // is still listed. Follow that My Scripts row or the next Save retries
    // the document and drops the edit.
    if (savedCode !== null && !msg.status_error_text && selectedScriptName
        && scriptIndex[selectedScriptName] && currentSelectedName
        && currentSelectedName !== selectedScriptName
        && scriptIndex[currentSelectedName]
        && scriptIndex[currentSelectedName].origin === "document"
        && scriptIndex[selectedScriptName].origin === "user"
        && storageNameForSaveAs(currentSelectedName) === selectedScriptName) {
      currentSelectedName = selectedScriptName;
    }
    syncDropdownOnly = true;
    updateToolbarState();
    var sentSelect = false;
    var select = getSelectEl();
    var hadDeletedScript = false;
    if (pendingDelete !== null && replyTo === pendingDelete.request) {
      hadDeletedScript = true;
      currentSelectedName = "";
      pendingDelete = null;
    }
    updateDropdown();
    if (hadDeletedScript) {
      var newName = select ? select.value : currentSelectedName;
      if (newName && scriptIndex[newName] !== undefined) {
        setEditorValueClean(scriptIndex[newName].code);
        setDataBindingVisible(currentOrigin === "analysis");
      } else {
        setEditorValueClean("");
        setDataBindingVisible(false);
      }
      sendSelectScript(newName);
      sentSelect = true;
    }
    // Show the new script only once the host confirms it, so the text always belongs to currentSelectedName.
    // An edit or a script switch made while New was in flight stays.
    // Skip while an unsaved prompt is open so a late New list cannot replace the buffer before the user answers.
    if (pendingNew !== null && replyTo === pendingNew.request) {
      var created = pendingNew;
      pendingNew = null;
      if (!msg.status_error_text && select && scriptIndex[created.key] && scriptIndex[created.key].code === NEW_SCRIPT_TEMPLATE) {
        if (pendingUnsavedAction === null && deferredAction === null && shown === created.from && window.editor && window.editor.getValue() === created.text) {
          select.value = created.key;
          switchToSelected();
          sentSelect = true;
        }
      }
    }
    if (msg.status_ok_text) {
      setStatus(msg.status_ok_text, "ok");
    }
    if (msg.status_error_text) {
      setStatus(msg.status_error_text, "error");
    }
    // Yes in the unsaved prompt: run the deferred action only after the save succeeded.
    if (deferredAction !== null && savedCode !== null && !msg.status_error_text) {
      runUnsavedAction(deferredAction);
      if (deferredAction.type === "switch") {
        sentSelect = true;
      }
    }
    // Keep LibreOffice's selection in step when the window stays on another script than the list named.
    if (!sentSelect && typeof msg.selected_script_name === "string" && currentSelectedName !== selectedScriptName) {
      sendSelectScript(currentSelectedName);
    }
  }

  function runUnsavedAction(action) {
    if (action.type === "switch") {
      var select = getSelectEl();
      if (select) {
        select.value = action.name;
        switchToSelected();
      }
    } else if (action.type === "new") {
      openScriptModal("new");
    }
  }

  function askIfDirty(action) {
    var api = uiApi();
    if (!api || !api.isDirty || !api.isDirty()) {
      return false;
    }
    // The host answers with unsaved_choice (Save / Don't save / Cancel).
    if (pendingUnsavedAction === null && window.pywebview && window.pywebview.api && window.pywebview.api.ask_unsaved) {
      pendingUnsavedAction = action;
      window.pywebview.api.ask_unsaved(currentSelectedName || t("this_script", "this script"), currentSessionId());
    }
    return true;
  }

  function onUnsavedChoice(msg) {
    var action = pendingUnsavedAction;
    if (action === null) {
      return;
    }
    if (msg.choice === "discard") {
      pendingUnsavedAction = null;
      runUnsavedAction(action);
    } else if (msg.choice === "save") {
      if (saveActiveScript(currentSelectedName, true)) {
        runPendingAfterSave = true;
      } else {
        pendingUnsavedAction = null;
        setStatus(t("no_script_selected_to_save", "No script is selected to save. Use Save As or choose Don't save."), "error");
      }
    } else {
      pendingUnsavedAction = null;
    }
  }

  function setDataBindingVisible(visible) {
    var label = document.getElementById("data-binding-label");
    var input = document.getElementById("data-binding-input");
    if (label) {
      label.classList.toggle("toolbar-hidden", !visible);
    }
    if (input) {
      input.classList.toggle("toolbar-hidden", !visible);
    }
  }

  function isBuiltInHelperOrigin(origin) {
    return origin !== "user" && origin !== "document" && origin !== "";
  }

  function updateToolbarState() {
    if (documentStale) {
      setStatus(
        t(
          "document_stale",
          "Document changed — close and reopen Run Python Script to edit document scripts."
        ),
        "error"
      );
    }
  }

  function handleScriptsManagerMessages(msg) {
    if (!msg) return;

    if (msg.type === "load") {
      pageSessionId = msg.session_id || "";
      pendingSave = null;
      pendingNew = null;
      saveAsFrom = null;
      pendingDelete = null;
      pendingUnsavedAction = null;
      runPendingAfterSave = false;
      hideScriptModal();
      if (window.waEditorUi && window.waEditorUi.applyUiFromLoad) {
        window.waEditorUi.applyUiFromLoad(msg);
      }
      applyScriptManagerChrome();

      currentMode = msg.mode || "calc_cell";
      var isRunScript = currentMode === "run_script";
      var container = getManagerContainer();
      if (container) {
        container.classList.toggle("toolbar-hidden", !isRunScript);
      }
      var btnNew = document.getElementById("btn-new-script");
      if (btnNew) {
        btnNew.classList.toggle("toolbar-hidden", !isRunScript);
      }
      if (isRunScript) {
        if (typeof msg.selected_script_name === "string") {
          selectedScriptName = msg.selected_script_name;
          currentSelectedName = selectedScriptName;
          currentOrigin = originFromName(selectedScriptName);
        }
        if (window.pywebview && window.pywebview.api && window.pywebview.api.request_scripts) {
          window.pywebview.api.request_scripts(pageSessionId);
          initialRequested = true;
        }
      } else {
        selectedScriptName = "";
        currentSelectedName = "";
        var select = getSelectEl();
        if (select) {
          select.innerHTML = "";
          select.value = "";
        }
      }
    } else if (msg.type === "scripts_list") {
      applyScriptsList(msg);
    } else if (msg.type === "script_stored") {
      var row = scriptIndex[msg.name] || scriptIndex[documentScriptListKey(msg.name)];
      if (row) {
        row.code = msg.code;
      }
    } else if (msg.type === "unsaved_choice") {
      onUnsavedChoice(msg);
    } else if (msg.type === "error") {
      // A save that times out answers with error, not scripts_list; a Run's error does not answer the save.
      if (msg.action !== "run") {
        var hasReplyTo = msg.reply_to !== undefined && msg.reply_to !== null;
        if (pendingSave !== null && msg.reply_to === pendingSave.request) {
          pendingSave = null;
          if (runPendingAfterSave) {
            pendingUnsavedAction = null;
            runPendingAfterSave = false;
          }
        } else if (!hasReplyTo && runPendingAfterSave) {
          // An untagged error unlocks the editor shell, so drop the deferred action too.
          pendingUnsavedAction = null;
          runPendingAfterSave = false;
        }
        if (saveAsFrom !== null && msg.reply_to === saveAsFrom.request) {
          if (currentSelectedName === saveAsFrom.key) {
            currentSelectedName = saveAsFrom.name;
            currentOrigin = saveAsFrom.origin;
          }
          saveAsFrom = null;
        }
        if (pendingNew !== null && msg.reply_to === pendingNew.request) {
          pendingNew = null;
        }
        if (pendingDelete !== null && msg.reply_to === pendingDelete.request) {
          currentSelectedName = pendingDelete.name;
          currentOrigin = originFromName(pendingDelete.name);
          pendingDelete = null;
        }
      }
    }
  }

  window.handleScriptsManagerMessage = function(msg) {
    if (Array.isArray(msg)) {
      for (var i = 0; i < msg.length; i++) {
        handleScriptsManagerMessages(msg[i]);
      }
    } else {
      handleScriptsManagerMessages(msg);
    }
  };

  // Script the editor text belongs to: "" while a delete is in flight so Run skips storing;
  // a name missing from the list when that script can no longer be read so the host refuses.
  window.waShownScript = function() {
    return currentSelectedName;
  };

  function sendSelectScript(name) {
    if (window.pywebview && window.pywebview.api && window.pywebview.api.select_script) {
      window.pywebview.api.select_script(name || "", currentSessionId());
    }
  }

  function updateDropdown() {
    var select = getSelectEl();
    if (!select) return;

    var lastVal = currentSelectedName || select.value || "";
    if (!lastVal && selectedScriptName) {
      lastVal = selectedScriptName;
    }

    select.innerHTML = "";

    for (var s = 0; s < scriptSections.length; s++) {
      var section = scriptSections[s];
      var scripts = section.scripts || {};
      var names = Object.keys(scripts).sort();
      if (!names.length) {
        continue;
      }
      var group = document.createElement("optgroup");
      group.label = section.title || section.id || t("scripts_fallback", "Scripts");
      for (var i = 0; i < names.length; i++) {
        var name = names[i];
        var opt = document.createElement("option");
        opt.value = name;
        opt.textContent = name;
        opt.dataset.origin = section.id || "user";
        group.appendChild(opt);
      }
      select.appendChild(group);
    }

    var restored = false;
    if (lastVal && scriptIndex[lastVal]) {
      select.value = lastVal;
      currentOrigin = scriptIndex[lastVal].origin;
      restored = true;
    }
    if (!restored && currentSelectedName) {
      // Keep the shown script name when the new list omits it; adopting another
      // row here would store this editor's text over that script on Run or Save.
      select.value = "";
      updateDeleteButtonVisibility();
      updateToolbarState();
      syncDropdownOnly = false;
      return;
    }
    if (!restored) {
      if (selectedScriptName && scriptIndex[selectedScriptName]) {
        select.value = selectedScriptName;
        currentOrigin = scriptIndex[selectedScriptName].origin;
      } else {
        var firstOption = select.querySelector("option");
        if (firstOption && firstOption.value && scriptIndex[firstOption.value]) {
          select.value = firstOption.value;
          currentOrigin = scriptIndex[firstOption.value].origin;
        } else {
          select.value = "";
          currentOrigin = "user";
        }
      }
    }
    currentSelectedName = select.value;
    updateDeleteButtonVisibility();
    updateToolbarState();
    if (syncDropdownOnly) {
      syncDropdownOnly = false;
    }
  }

  function updateDeleteButtonVisibility() {
    var deleteBtn = getDeleteBtn();
    if (deleteBtn) {
      deleteBtn.classList.toggle("toolbar-hidden", false);
    }
  }  // WARNING: If you change dropdown selection logic, also update _ScriptSelectListener in:
  // plugin/scripting/python_runner_ui.py
  function onDropdownChange() {
    var select = getSelectEl();
    if (!select) return;

    var name = select.value;
    if (name === currentSelectedName) {
      return;
    }
    if (askIfDirty({ type: "switch", name: name })) {
      select.value = currentSelectedName;
      return;
    }
    switchToSelected();
  }

  function switchToSelected() {
    var select = getSelectEl();
    var name = select.value;
    currentSelectedName = name;
    saveAsFrom = null;
    var selectedOpt = select.options[select.selectedIndex];
    if (name && scriptIndex[name]) {
      currentOrigin = scriptIndex[name].origin;
    } else if (selectedOpt && selectedOpt.dataset && selectedOpt.dataset.origin) {
      currentOrigin = selectedOpt.dataset.origin;
    } else {
      currentOrigin = "user";
    }
    updateToolbarState();

    if (name && scriptIndex[name] !== undefined) {
      if (window.editor) {
        setEditorValueClean(scriptIndex[name].code);
        setStatus(fmt("loaded_script", name), "ok");
      }
      setDataBindingVisible(currentOrigin === "analysis");
    } else {
      setDataBindingVisible(false);
    }
    sendSelectScript(name);
  }

  // Save As prefills the storage name. The dropdown value for a document or
  // helper script is the display key ("[Doc] Regional", "[Vision] Blur").
  // Sending that key with origin "user" makes save_user_script reject it as
  // a reserved prefix. The native dialog prefills resolve_script_picker_entry's
  // real name. User-script keys have no prefix and stay unchanged.
  function storageNameForSaveAs(displayName) {
    var entry = scriptIndex[displayName];
    var origin = entry ? (entry.origin || "") : currentOrigin;
    if (origin === "user" || origin === "") {
      return displayName;
    }
    var marker = "] ";
    var at = displayName.indexOf(marker);
    if (at > 0 && displayName.charAt(0) === "[") {
      return displayName.substring(at + marker.length);
    }
    return displayName;
  }

  // Bugfix: scripts_list keys This Document with the [Doc] display name
  // (document_script_display_name / DOC_SCRIPT_DISPLAY_PREFIX). New / Save As
  // still passes the raw name the user typed. That lookup missed the row, so
  // confirm() never ran and save_document_script replaced the existing script.
  // A name that is already a display key is left unchanged, so a typed "[Doc] Regional" still matches the row. Save As prefills the storage name via storageNameForSaveAs.
  // My Scripts keys stay the raw name.
  function documentScriptListKey(name) {
    var prefix = "[Doc] ";
    return name.indexOf(prefix) === 0 ? name : prefix + name;
  }

  function originFromName(displayName) {
    if (scriptIndex[displayName]) {
      return scriptIndex[displayName].origin;
    }
    return displayName.indexOf("[Doc] ") === 0 ? "document" : "user";
  }

  function scriptExistsInSection(sectionId, name) {
    var lookup = sectionId === "document" ? documentScriptListKey(name) : name;
    for (var s = 0; s < scriptSections.length; s++) {
      if (scriptSections[s].id === sectionId) {
        var scripts = scriptSections[s].scripts || {};
        return scripts[lookup] !== undefined;
      }
    }
    return false;
  }

  var currentModalAction = "new";

  function getNewScriptModal() {
    return document.getElementById("new-script-modal");
  }

  function openScriptModal(action) {
    currentModalAction = action || "new";
    var modal = getNewScriptModal();
    if (!modal) return;
    var nameInput = document.getElementById("new-script-name-input");
    var attachCheck = document.getElementById("new-script-attach-check");
    var modalTitle = document.getElementById("new-script-modal-title");
    var btnCreate = document.getElementById("btn-new-script-create");
    var canWriteDocument = documentAvailable && !documentReadonly && !documentStale;

    if (modalTitle) {
      modalTitle.textContent = currentModalAction === "save_as"
        ? t("save_as_title", "Save Script As")
        : t("new_script_title", "New Python Script");
    }
    if (btnCreate) {
      btnCreate.textContent = currentModalAction === "save_as"
        ? t("save_label", "Save")
        : t("create_label", "Create");
    }
    if (nameInput) {
      nameInput.value = currentModalAction === "save_as" ? storageNameForSaveAs(currentSelectedName || "") : "";
    }
    if (attachCheck) {
      if (currentModalAction === "save_as") {
        attachCheck.checked = (currentOrigin === "document") && canWriteDocument;
      } else {
        attachCheck.checked = canWriteDocument;
      }
      attachCheck.disabled = !canWriteDocument;
    }
    attachCheckboxLabel();
    modal.classList.remove("toolbar-hidden");
    if (nameInput) {
      setTimeout(function() {
        nameInput.focus();
        if (currentModalAction === "save_as") {
          nameInput.select();
        }
      }, 50);
    }
  }

  function hideScriptModal() {
    var modal = getNewScriptModal();
    if (modal) {
      modal.classList.add("toolbar-hidden");
    }
  }

  function closeScriptModal() {
    hideScriptModal();
    if (window.editor) {
      window.editor.focus();
    }
  }

  function startPendingSave(req, code, lock) {
    pendingSave = { request: req, code: code };
    if (lock || runPendingAfterSave) {
      var api = uiApi();
      if (api && api.setSavePendingLoad) {
        api.setSavePendingLoad(true, req);
      }
    }
  }

  // WARNING: If you change script creation/save-as modal logic, also update:
  // plugin/scripting/python_runner_ui.py (_on_new, _on_save_as)
  // and dialog layout in extension/Dialogs/NewScriptDialog.xdl
  function onConfirmScriptModal() {
    var nameInput = document.getElementById("new-script-name-input");
    var name = nameInput ? nameInput.value.trim() : "";
    if (!name) {
      setStatus(t("script_name_required", "Script name cannot be empty."), "error");
      if (nameInput) nameInput.focus();
      return;
    }
    var attachCheck = document.getElementById("new-script-attach-check");
    var origin = (attachCheck && attachCheck.checked && documentAvailable && !documentReadonly && !documentStale)
      ? "document"
      : "user";

    var overwrite = scriptExistsInSection(origin, name);
    if (overwrite) {
      var msgKey = origin === "document" ? "attach_overwrite_confirm" : "copy_overwrite_confirm";
      if (!confirm(fmt(msgKey, name))) {
        return;
      }
    }

    // The list key, not the typed name: a My Scripts entry can have the same typed name.
    var key = origin === "document" ? documentScriptListKey(name) : name;
    var text = window.editor ? window.editor.getValue() : "";
    var code = text;
    var req = nextRequest();
    if (currentModalAction === "new") {
      code = NEW_SCRIPT_TEMPLATE;
      pendingNew = { key: key, from: currentSelectedName, text: text, request: req };
    } else {
      saveAsFrom = { name: currentSelectedName, origin: currentOrigin, key: key, request: req };
      currentSelectedName = key;
      currentOrigin = origin;
      startPendingSave(req, code, false);
      forgetRunSnapshot();
    }
    if (window.pywebview && window.pywebview.api && window.pywebview.api.save_script) {
      window.pywebview.api.save_script(name, code, origin, false, currentSessionId(), req);
      setStatus(fmt("saving_script", name), "ok");
    }
    closeScriptModal();
  }

  // Save *activeScript* through save_script; the matching scripts_list reply clears dirty.
  function saveActiveScript(activeScript, lockForUnsaved) {
    if (!activeScript) {
      return false;
    }
    if (window.editor && window.pywebview && window.pywebview.api && window.pywebview.api.save_script) {
      var code = window.editor.getValue();
      var origin = scriptIndex[activeScript] ? scriptIndex[activeScript].origin : currentOrigin;
      var req = nextRequest();
      forgetRunSnapshot();
      var api = uiApi();
      var requested = api && api.lockForRequestedSave
        ? api.lockForRequestedSave(req)
        : false;
      startPendingSave(req, code, lockForUnsaved && !requested);
      window.pywebview.api.save_script(activeScript, code, origin, requested, currentSessionId(), req);
      setStatus(fmt("saving_script", activeScript), "ok");
      return true;
    }
    return false;
  }

  // WARNING: If you change Save As logic, also update _on_save_as in:
  // plugin/scripting/python_runner_ui.py
  function onSaveAs() {
    openScriptModal("save_as");
  }

  // WARNING: If you change Delete logic, also update _on_delete in:
  // plugin/scripting/python_runner_ui.py
  function onDeleteScript() {
    var name = currentSelectedName;
    if (!name) {
      return;
    }

    if (confirm(fmt("delete_confirm", name))) {
      if (scriptIndex[name] && isBuiltInHelperOrigin(scriptIndex[name].origin)) {
        setStatus(t("builtin_cannot_delete", "Built-in helpers cannot be deleted."), "error");
        return;
      }
      if (window.pywebview && window.pywebview.api && window.pywebview.api.delete_script) {
        var origin = scriptIndex[name] ? scriptIndex[name].origin : currentOrigin;
        var req = nextRequest();
        pendingDelete = { name: name, request: req };
        currentSelectedName = "";
        currentOrigin = "user";
        window.pywebview.api.delete_script(name, origin, currentSessionId(), req);
        setStatus(fmt("deleting_script", name), "ok");
      }
    }
  }

  function setupInterception() {
    if (window.pywebview && window.pywebview.api) {
      var originalPoll = window.pywebview.api.poll_messages;
      if (originalPoll && !originalPoll.__intercepted) {
        window.pywebview.api.poll_messages = function() {
          return originalPoll.apply(this, arguments).then(function(messages) {
            if (messages && messages.length) {
              window.handleScriptsManagerMessage(messages);
            }
            return messages;
          });
        };
        window.pywebview.api.poll_messages.__intercepted = true;
      }
    }
  }

  function ensureInitialRequest() {
    if (initialRequested) return;
    setupInterception();
    if (window.pywebview && window.pywebview.api && window.pywebview.api.request_scripts) {
      var btnRun = document.getElementById("btn-run");
      var isRunScript = (currentMode === "run_script") || (btnRun && !btnRun.classList.contains("toolbar-hidden"));
      if (isRunScript) {
        var container = getManagerContainer();
        if (container) container.classList.remove("toolbar-hidden");
        var btnNew = document.getElementById("btn-new-script");
        if (btnNew) btnNew.classList.remove("toolbar-hidden");
        window.pywebview.api.request_scripts(currentSessionId());
        initialRequested = true;
      }
    }
  }

  ensureInitialRequest();
  var pollInterval = setInterval(function() {
    ensureInitialRequest();
    if (initialRequested) {
      clearInterval(pollInterval);
    }
  }, 100);

  document.addEventListener("DOMContentLoaded", function() {
    applyScriptManagerChrome();

    var btnNew = document.getElementById("btn-new-script");
    if (btnNew) {
      btnNew.addEventListener("click", function() {
        // Create replaces the buffer with the starter template, so ask before the modal opens.
        if (askIfDirty({ type: "new" })) {
          return;
        }
        openScriptModal("new");
      });
    }

    var btnCreate = document.getElementById("btn-new-script-create");
    if (btnCreate) {
      btnCreate.addEventListener("click", onConfirmScriptModal);
    }

    var btnCancelModal = document.getElementById("btn-new-script-cancel");
    if (btnCancelModal) {
      btnCancelModal.addEventListener("click", closeScriptModal);
    }

    var nameInput = document.getElementById("new-script-name-input");
    if (nameInput) {
      nameInput.addEventListener("keydown", function(e) {
        if (e.key === "Enter") {
          e.preventDefault();
          onConfirmScriptModal();
        } else if (e.key === "Escape") {
          e.preventDefault();
          closeScriptModal();
        }
      });
    }

    var select = getSelectEl();
    if (select) {
      select.addEventListener("change", onDropdownChange);
    }

    var btnSaveAs = document.getElementById("btn-save-as");
    if (btnSaveAs) {
      btnSaveAs.addEventListener("click", onSaveAs);
    }

    var btnDelete = getDeleteBtn();
    if (btnDelete) {
      btnDelete.addEventListener("click", onDeleteScript);
    }

    var btnSave = document.getElementById("btn-save");
    if (btnSave) {
      btnSave.addEventListener("click", function(event) {
        var container = getManagerContainer();
        var isRunScriptActive = currentMode === "run_script" && container && !container.classList.contains("toolbar-hidden");
        if (!isRunScriptActive) {
          return;
        }
        // After load or Save As, the dropdown still shows the previous script until scripts_list arrives.
        // While a delete is in flight currentSelectedName is empty, and the plain Save path would write
        // this text over whichever script the host selects next.
        var activeScript = currentSelectedName || (pendingDelete ? pendingDelete.name : "");
        if (activeScript) {
          event.stopImmediatePropagation();
          event.preventDefault();
          saveActiveScript(activeScript);
        }
      }, true);
    }
  });

})();
