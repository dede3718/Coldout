// Coldout front-end helpers: theme, toasts, confirm dialog, unsaved-changes guard,
// drag-to-reorder and keyboard shortcuts. Pages work without JS for the basics.

(() => {
  "use strict";

  // ---- Theme ----------------------------------------------------------------------------
  // Settings > Appearance. No value = follow Windows. base.html applies it before the first paint.
  document.querySelectorAll("[data-theme-choice]").forEach((radio) => {
    radio.checked = radio.value === (document.documentElement.dataset.theme || "");
    radio.addEventListener("change", () => {
      if (radio.value) document.documentElement.dataset.theme = radio.value;
      else delete document.documentElement.dataset.theme;
      try { radio.value ? localStorage.setItem("coldout-theme", radio.value) : localStorage.removeItem("coldout-theme"); }
      catch (_) { /* storage unavailable */ }
    });
  });

  // ---- Own window (Coldout.pyw) ----------------------------------------------------------
  // Coldout checks your email by itself: show what it found, and check again when you come back to the window.
  // (The page listens to /presence in base.html, which passes these events on.)
  window.addEventListener("coldout:synced", () => document.body.dispatchEvent(new CustomEvent("contactsChanged")));
  window.addEventListener("coldout:account", () => { if (location.pathname === "/settings" && !isDirty()) location.href = "/settings"; });
  const checkEmail = () => {
    if (document.visibilityState === "visible" && "syncing" in document.body.dataset) {
      fetch("/sync/nudge", { method: "POST" }).catch(() => { /* Coldout is closing */ });
    }
  };
  window.addEventListener("focus", checkEmail);
  document.addEventListener("visibilitychange", checkEmail);

  // The window belongs to Edge: send links to websites to the default browser, where you're signed in.
  document.addEventListener("click", (e) => {
    const link = e.target.closest('a[target="_blank"]');
    if (!link || !matchMedia("(display-mode: standalone)").matches) return;
    e.preventDefault();
    fetch("/open-link", { method: "POST", body: new URLSearchParams({ url: link.href }) })
      .then((r) => { if (!r.ok) throw new Error(); })
      .catch(() => toast("Couldn't open that link.", "error"));
  });

  // ---- Toasts ---------------------------------------------------------------------------
  // action (optional): {label, url} — e.g. "Undo", POSTed via htmx; the response brings its own events.
  function toast(message, kind = "success", action = null) {
    const box = document.getElementById("toasts");
    if (!box || !message) return;
    const el = document.createElement("div");
    el.className = `toast toast-${kind}`;
    el.setAttribute("role", kind === "error" ? "alert" : "status");
    const text = document.createElement("span");
    text.textContent = message;
    el.appendChild(text);
    if (action) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "toast-action";
      btn.textContent = action.label;
      btn.addEventListener("click", () => { el.remove(); htmx.ajax("POST", action.url, { swap: "none" }); });
      el.appendChild(btn);
    }
    box.querySelectorAll(".toast:not(:has(button))").forEach((old) => old.remove());  // the newest message is enough
    box.appendChild(el);
    while (box.children.length > 3) box.firstElementChild.remove();
    setTimeout(() => el.remove(), action ? 10000 : kind === "error" ? 7000 : 4500);
  }
  window.coldoutToast = toast;
  document.body.addEventListener("toast", (e) => toast(e.detail.message, e.detail.kind, e.detail.action));
  const flash = document.getElementById("flash-data");
  if (flash) {
    try { const f = JSON.parse(flash.textContent); toast(f.message, f.kind); } catch (_) {}
  }
  document.body.addEventListener("htmx:responseError", (e) => {
    toast(e.detail.xhr.responseText || "Something went wrong.", "error");
  });
  document.body.addEventListener("htmx:sendError", () => {
    toast("Can't reach Coldout. Is the app still running?", "error");
  });

  // ---- Confirm dialog -------------------------------------------------------------------
  const dialog = document.getElementById("confirm-dialog");
  // Resolves from the button clicks directly (the dialog "close" event proved unreliable).
  function askConfirm(el) {
    return new Promise((resolve) => {
      const ok = dialog.querySelector(".confirm-ok");
      const cancel = dialog.querySelector(".confirm-cancel");
      dialog.querySelector(".confirm-text").textContent = el.dataset.confirm;
      ok.textContent = el.dataset.confirmOk || "Confirm";
      const finish = (answer) => {
        ok.removeEventListener("click", onOk);
        cancel.removeEventListener("click", onCancel);
        dialog.removeEventListener("cancel", onCancel);
        dialog.removeEventListener("click", onBackdrop);
        if (dialog.open) dialog.close();
        resolve(answer);
      };
      const onOk = () => finish(true);
      const onCancel = (e) => { e.preventDefault(); finish(false); };  // Esc fires "cancel"
      const onBackdrop = (e) => { if (e.target === dialog) finish(false); };
      ok.addEventListener("click", onOk);
      cancel.addEventListener("click", onCancel);
      dialog.addEventListener("cancel", onCancel);
      dialog.addEventListener("click", onBackdrop);
      dialog.showModal();
      ok.focus();
    });
  }
  // Plain forms
  document.addEventListener("submit", async (e) => {
    const form = e.target;
    if (!form.dataset.confirm || form.dataset.confirmed) return;
    if (form.matches("[hx-post], [hx-get]")) return;  // htmx forms are confirmed via htmx:confirm below
    e.preventDefault();
    if (await askConfirm(form)) { form.dataset.confirmed = "1"; form.requestSubmit(); }
  });
  // htmx-powered buttons
  document.body.addEventListener("htmx:confirm", async (e) => {
    const el = e.detail.elt;
    if (!el.dataset.confirm) return;
    e.preventDefault();
    if (await askConfirm(el)) e.detail.issueRequest(true);
  });

  // ---- Unsaved changes guard ------------------------------------------------------------
  // Each form[data-warn-unsaved] gets data-dirty once edited; a fresh form from the server is clean.
  const isDirty = (root = document) => !!root.querySelector("form[data-warn-unsaved][data-dirty]");
  const markDirty = (e) => { const f = e.target.form || e.target.closest("form"); if (f?.matches("[data-warn-unsaved]")) f.dataset.dirty = "1"; };
  document.addEventListener("input", markDirty);
  document.addEventListener("change", markDirty);
  document.addEventListener("submit", (e) => { delete e.target.dataset.dirty; });
  // A save that didn't reach Coldout, or that it couldn't handle: the form still holds unsaved changes.
  document.body.addEventListener("htmx:afterRequest", (e) => {
    const form = e.detail.elt;
    if (e.detail.successful || !form.matches?.("form[data-warn-unsaved]")) return;
    form.dataset.dirty = "1";
    [...form.elements].forEach((field) => { field._edited = true; });
  });
  const confirmDiscard = () => askConfirm({ dataset: {
    confirm: "You have unsaved changes. Leave without saving?", confirmOk: "Leave without saving",
  } });
  // In-app links: our own dialog (reliable everywhere). Closing/reloading the tab: browser prompt.
  document.addEventListener("click", async (e) => {
    const link = e.target.closest("a[href]");
    if (!link || link.target === "_blank" || link.href.startsWith("mailto:") || e.ctrlKey || e.metaKey || e.shiftKey) return;
    if (filters() && link.matches("[data-stage-tab], [data-stage-tab-link]")) return;  // stays on the page
    if (!isDirty()) return;
    e.preventDefault();
    if (await confirmDiscard()) {
      document.querySelectorAll("form[data-dirty]").forEach((f) => delete f.dataset.dirty);
      location.href = link.href;
    }
  });
  window.addEventListener("beforeunload", (e) => { if (isDirty()) { e.preventDefault(); e.returnValue = ""; } });

  // ---- Side panel (drawer) --------------------------------------------------------------
  const drawer = document.getElementById("drawer");
  const drawerBody = document.getElementById("drawer-body");
  let lastFocus = null;
  const drawerOpen = () => drawer.classList.contains("open");
  function openDrawer() {
    if (!drawerOpen()) lastFocus = document.activeElement;
    drawer.classList.add("open");
    document.body.classList.add("drawer-open");
    drawer.setAttribute("aria-hidden", "false");
  }
  async function closeDrawer(force = false) {
    if (!drawerOpen()) return;
    if (!force && isDirty(drawer) && !(await confirmDiscard())) return;
    drawer.classList.remove("open");
    document.body.classList.remove("drawer-open");
    drawer.setAttribute("aria-hidden", "true");
    selectedUrl = null;
    markSelected();
    setTimeout(() => { if (!drawerOpen()) drawerBody.innerHTML = ""; }, 250);
    if (lastFocus && document.body.contains(lastFocus)) lastFocus.focus();
  }
  // Remember which row/card opened the panel, and keep it highlighted across list refreshes.
  let selectedUrl = null;
  function markSelected() {
    document.querySelectorAll(".is-selected").forEach((el) => el.classList.remove("is-selected"));
    if (!selectedUrl || !drawerOpen()) return;
    document.querySelectorAll(`.person[hx-get="${selectedUrl}"], .reply [hx-get="${selectedUrl}"]`)
      .forEach((el) => (el.closest(".reply") || el).classList.add("is-selected"));
  }
  document.body.addEventListener("htmx:afterSettle", markSelected);
  document.body.addEventListener("htmx:afterSwap", (e) => {
    if (e.detail.target !== drawerBody) return;
    const source = e.detail.requestConfig?.elt;
    if (source?.matches?.(".person[hx-get], .reply [hx-get]")) selectedUrl = source.getAttribute("hx-get");
    else if (e.detail.requestConfig?.verb === "get") selectedUrl = null;
    const wasOpen = drawerOpen();
    openDrawer();
    markSelected();
    if (!wasOpen) {
      const first = drawerBody.querySelector("input:not([type=hidden]), select, textarea");
      (drawerBody.querySelector("[data-autofocus]") || first)?.focus({ preventScroll: true });
    }
  });
  // Opening another contact while the panel has unsaved edits: ask first.
  document.body.addEventListener("htmx:confirm", async (e) => {
    if (e.detail.target !== drawerBody || e.detail.verb !== "get" || !isDirty(drawer)) return;
    e.preventDefault();
    if (!(await confirmDiscard())) return;
    drawerBody.querySelectorAll("[name]").forEach((field) => { field._edited = false; });
    e.detail.issueRequest(true);
  });
  // The panel is redrawn as a whole (stage change, save, refresh). Carry over what you typed and haven't
  // saved, so it is never lost: fields you edited are filled in again in the new version of the same form.
  const markEdited = (e) => { e.target._edited = true; };
  drawerBody.addEventListener("input", markEdited);
  drawerBody.addEventListener("change", markEdited);
  document.body.addEventListener("htmx:beforeRequest", (e) => {  // being saved now: only later typing counts
    const form = e.detail.elt;
    if (form.matches?.("form[data-warn-unsaved]")) [...form.elements].forEach((field) => { field._edited = false; });
  });
  const shownContact = () => drawerBody.querySelector("[data-contact-id]")?.dataset.contactId;
  const panelForms = () => [...drawerBody.querySelectorAll("form[hx-post]")];
  function takeEdits() {
    return { contact: shownContact(), fields: panelForms().flatMap((form) => [...form.elements]
      .filter((field) => field._edited && field.name)
      .map((field) => ({ form: form.getAttribute("hx-post"), name: field.name, value: field.value }))) };
  }
  function putEditsBack(edits) {
    if (!edits || edits.contact !== shownContact()) return;
    for (const { form, name, value } of edits.fields) {
      const field = panelForms().find((f) => f.getAttribute("hx-post") === form)?.elements[name];
      if (!field || field.value === value) continue;
      field.value = value;
      const folded = field.closest("details");
      if (folded) folded.open = true;
      field.dispatchEvent(new Event("change", { bubbles: true }));  // marks it unsaved; a draft saves at once
    }
  }
  let carriedEdits = null;
  document.body.addEventListener("htmx:beforeSwap", (e) => {
    if (e.detail.target === drawerBody && e.detail.shouldSwap) carriedEdits = takeEdits();
  });
  document.body.addEventListener("htmx:afterSettle", (e) => {
    if (e.detail.target !== drawerBody) return;
    putEditsBack(carriedEdits);
    carriedEdits = null;
  });
  const typingInPanel = () => drawerBody.contains(document.activeElement) && document.activeElement._edited;
  // Server says a contact was removed/deleted: close the panel only if it shows that contact.
  document.body.addEventListener("closeDrawer", (e) => {
    const contact = e.detail?.contact;
    const shown = drawerBody.querySelector("[data-contact-id]")?.dataset.contactId;
    if (contact == null || String(contact) === shown) closeDrawer(true);
  });
  document.addEventListener("click", (e) => { if (e.target.closest("[data-drawer-close]")) closeDrawer(); });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && drawerOpen() && !document.getElementById("confirm-dialog").open) {
      e.preventDefault();
      closeDrawer();
    }
  });

  // ---- File drop zone & one-shot forms --------------------------------------------------
  document.querySelectorAll("[data-dropzone]").forEach((zone) => {
    const input = zone.querySelector("input[type=file]");
    const label = zone.querySelector("[data-filename]");
    const show = () => { label.textContent = input.files[0] ? `Selected: ${input.files[0].name}` : ""; };
    input.addEventListener("change", show);
    ["dragenter", "dragover"].forEach((t) => zone.addEventListener(t, (e) => { e.preventDefault(); zone.classList.add("dragging"); }));
    ["dragleave", "drop"].forEach((t) => zone.addEventListener(t, () => zone.classList.remove("dragging")));
    zone.addEventListener("drop", (e) => {
      e.preventDefault();
      if (!e.dataTransfer.files.length) return;
      input.files = e.dataTransfer.files;
      show();
      zone.closest("form").requestSubmit();
    });
  });
  // ---- Stage tabs: switch stage without reloading the page -----------------------------
  const filters = () => document.getElementById("table-filters");
  function slideTab(stageId) {
    const nav = document.getElementById("stage-tabs");
    const from = nav?.querySelector("[aria-current]");
    const to = [...(nav?.querySelectorAll("[data-stage-tab]") ?? [])].find((el) => el.dataset.stageId === String(stageId));
    if (!from || !to || from === to || innerWidth <= 760 || matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    nav.querySelector(".tab-slide")?.remove();
    const tab = Object.assign(document.createElement("i"), { className: "tab-slide" });
    tab.style.height = `${to.offsetHeight}px`;
    nav.append(tab);
    nav.classList.add("is-sliding");
    const at = (el) => ({ transform: `translateY(${el.offsetTop}px)` });
    tab.animate([at(from), at(to)], { duration: 160, easing: "cubic-bezier(.2, .8, .2, 1)", fill: "forwards" }).finished
      .then(() => { if (tab.isConnected) { tab.remove(); nav.classList.remove("is-sliding"); } });
  }
  function showStage(stageId) {
    const form = filters();
    if (!form) return false;
    form.elements.stage.value = stageId;
    slideTab(stageId);
    document.querySelectorAll("[data-stage-tab]").forEach((t) => {
      const on = t.dataset.stageId === String(stageId);
      on ? t.setAttribute("aria-current", "page") : t.removeAttribute("aria-current");
    });
    selected.clear();  // a selection belongs to the list you made it in
    const url = new URL(location.href);
    stageId ? url.searchParams.set("stage", stageId) : url.searchParams.delete("stage");
    url.searchParams.delete("sort");
    form.elements.sort.value = "";  // let the server pick the best sort for this stage
    history.replaceState(null, "", url);
    htmx.trigger(form, "submit");
    return true;
  }
  document.addEventListener("click", (e) => {
    const tab = e.target.closest("[data-stage-tab], [data-stage-tab-link]");
    if (!tab || e.ctrlKey || e.metaKey || e.shiftKey || suppressClick) return;
    const id = tab.dataset.stageTabLink ?? tab.dataset.stageId;
    if (showStage(id)) e.preventDefault();
  });

  // Refreshing the list must not move the page (a focused row being replaced made it jump).
  let listScroll = null;
  document.body.addEventListener("htmx:beforeSwap", (e) => {
    if (e.detail.target.id === "rows" || e.detail.target.id === "stage-tabs") listScroll ??= scrollY;
  });
  const restoreListScroll = () => {
    if (listScroll !== null && Math.abs(scrollY - listScroll) > 1) scrollTo(0, listScroll);
  };
  document.body.addEventListener("htmx:afterSwap", restoreListScroll);

  // A stage that just gained someone answers with a small bump of its number.
  let stepCounts = null;
  const readSteps = () => new Map([...document.querySelectorAll(".stage-tab")].map((t) => [t.dataset.stageId, +t.querySelector(".step").textContent || 0]));
  document.body.addEventListener("htmx:beforeSwap", (e) => { if (e.detail.target.id === "stage-tabs") stepCounts = readSteps(); });
  document.body.addEventListener("htmx:afterSettle", () => {
    if (!stepCounts) return;
    const before = stepCounts;
    stepCounts = null;
    readSteps().forEach((n, id) => {
      if (n > (before.get(id) ?? n)) document.querySelector(`.stage-tab[data-stage-id="${id}"] .step`).classList.add("is-new");
    });
  });
  document.body.addEventListener("htmx:afterSettle", (e) => {
    restoreListScroll();
    if (e.detail.target.id === "rows") listScroll = null;
  });

  // ---- Drag contacts onto a stage tab to move them ---------------------------------------
  // Pointer-based (mouse, pen, touch). Mouse/pen: drag starts after moving 6px.
  // Touch: hold 350ms first, so a normal swipe still scrolls the list.
  let drag = null;
  let suppressClick = false;
  const tabUnder = (x, y) => document.elementFromPoint(x, y)?.closest("[data-stage-tab]");
  function startDrag() {
    const row = drag.row;
    const id = row.dataset.dragId;
    const ids = selected.has(id) && selected.size > 1 ? [...selected] : [id];
    const ghost = document.createElement("div");
    ghost.className = "drag-ghost";
    ghost.textContent = ids.length > 1 ? `${ids.length} contacts` : row.dataset.ctxName;
    document.body.appendChild(ghost);
    Object.assign(drag, { active: true, ids, ghost });
    document.body.classList.add("is-dragging");
    document.querySelectorAll("[data-drag-id]").forEach((el) => {
      if (ids.includes(el.dataset.dragId)) el.classList.add("is-drag-source");
    });
    window.getSelection()?.removeAllRanges();
    if (navigator.vibrate && drag.type === "touch") navigator.vibrate(15);
  }
  function moveGhost(x, y) {
    drag.ghost.style.transform = `translate(${x + 14}px, ${y + 10}px)`;
    const tab = tabUnder(x, y);
    document.querySelectorAll(".stage-tab.drop-over").forEach((t) => t !== tab && t.classList.remove("drop-over"));
    if (tab && tab.dataset.stageId) tab.classList.add("drop-over");
  }
  function endDrag(x, y, cancelled = false) {
    clearTimeout(drag.timer);
    if (drag.active) {
      const tab = cancelled ? null : tabUnder(x, y);
      const stageId = tab?.dataset.stageId;
      if (stageId) {
        const sameStage = drag.ids.length === 1 && drag.row.dataset.stageId === stageId;
        if (!sameStage) {
          htmx.ajax("POST", document.getElementById("bulk-bar").getAttribute("hx-post"), {
            values: { action: "move", stage_id: stageId, ids: drag.ids }, swap: "none",
          });
        }
      }
      drag.ghost.remove();
      document.body.classList.remove("is-dragging");
      document.querySelectorAll(".is-drag-source").forEach((r) => r.classList.remove("is-drag-source"));
      document.querySelectorAll(".drop-over").forEach((t) => t.classList.remove("drop-over"));
      suppressClick = true;  // the pointerup must not also open a panel or switch tab
      setTimeout(() => { suppressClick = false; }, 0);
    }
    drag = null;
  }
  document.addEventListener("pointerdown", (e) => {
    const row = e.target.closest("[data-drag-id]");
    if (!row || e.button !== 0 || e.target.closest(".select-cell, .said, a, button, input, select, textarea")) return;
    drag = { row, x: e.clientX, y: e.clientY, type: e.pointerType, active: false, timer: null };
    if (e.pointerType === "touch") {
      drag.timer = setTimeout(() => { if (drag && !drag.active) { startDrag(); moveGhost(drag.x, drag.y); } }, 350);
    }
  });
  document.addEventListener("pointermove", (e) => {
    if (!drag) return;
    const dist = Math.hypot(e.clientX - drag.x, e.clientY - drag.y);
    if (!drag.active) {
      if (drag.type === "touch") { if (dist > 8) { clearTimeout(drag.timer); drag = null; } return; }  // scrolling
      if (dist < 6) return;
      startDrag();
    }
    e.preventDefault();
    moveGhost(e.clientX, e.clientY);
  });
  document.addEventListener("touchmove", (e) => { if (drag?.active) e.preventDefault(); }, { passive: false });
  document.addEventListener("pointerup", (e) => { if (drag) endDrag(e.clientX, e.clientY); });
  document.addEventListener("pointercancel", () => { if (drag) endDrag(0, 0, true); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape" && drag?.active) endDrag(0, 0, true); });
  document.addEventListener("click", (e) => {
    if (suppressClick) { e.stopPropagation(); e.preventDefault(); }
  }, true);

  // ---- Table: select several contacts, then move/remove them in one go -----------------
  const selected = new Set();
  const bulkBar = () => document.getElementById("bulk-bar");
  function syncSelection() {
    const boxes = [...document.querySelectorAll("[data-select-id]")];
    boxes.forEach((b) => { b.checked = selected.has(b.dataset.selectId); b.closest("tr").classList.toggle("is-checked", b.checked); });
    const all = document.querySelector("[data-select-all]");
    if (all) {
      const visible = boxes.filter((b) => b.checked).length;
      all.checked = boxes.length > 0 && visible === boxes.length;
      all.indeterminate = visible > 0 && visible < boxes.length;
    }
    const bar = bulkBar();
    if (bar) {
      bar.hidden = selected.size === 0;
      bar.querySelector("[data-selected-count]").textContent = selected.size;
    }
  }
  document.addEventListener("change", (e) => {
    if (e.target.matches("[data-select-id]")) {
      e.target.checked ? selected.add(e.target.dataset.selectId) : selected.delete(e.target.dataset.selectId);
      syncSelection();
    } else if (e.target.matches("[data-select-all]")) {
      document.querySelectorAll("[data-select-id]").forEach((b) => {
        e.target.checked ? selected.add(b.dataset.selectId) : selected.delete(b.dataset.selectId);
      });
      syncSelection();
    }
  });
  document.body.addEventListener("htmx:afterSettle", syncSelection);
  document.body.addEventListener("selectionDone", () => { selected.clear(); syncSelection(); });
  document.addEventListener("click", async (e) => {
    if (e.target.closest("[data-clear-selection]")) { selected.clear(); syncSelection(); }
    if (e.target.closest("[data-bulk-remove]")) {
      const n = selected.size;
      const ok = await askConfirm({ dataset: {
        confirm: `Remove ${n} contact${n > 1 ? "s" : ""} from this campaign? You can undo right after.`,
        confirmOk: "Remove" } });
      if (ok) htmx.ajax("POST", bulkBar().getAttribute("hx-post"), { values: { action: "remove", ids: [...selected] }, swap: "none" });
    }
  });
  document.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-bulk-draft]");
    if (!btn) return;
    const n = selected.size;
    if (n > Number(btn.dataset.max)) {
      toast(`Please pick at most ${btn.dataset.max} contacts at a time (${n} selected).`, "error");
      return;
    }
    await draftFor([...selected]);
  });
  // "Draft N emails" at the top of a stage: contacts to write to who have no draft yet.
  document.addEventListener("click", (e) => {
    const btn = e.target.closest("#draft-all");
    if (btn) draftFor(btn.dataset.draftIds.split(","));
  });
  async function draftFor(ids) {
    const n = ids.length;
    const ok = await askConfirm({ dataset: {
      confirm: `Let Claude write ${n} draft${n > 1 ? "s" : ""}? Nothing is sent until you press Send. ` +
               "Contacts who already have a draft, have replied, or have no email address are skipped.",
      confirmOk: `Write ${n} draft${n > 1 ? "s" : ""}` } });
    if (ok) htmx.ajax("POST", bulkBar().getAttribute("hx-post"), { values: { action: "draft", ids }, swap: "none" });
  }
  // The Move button submits the bar; add the selected ids to that request.
  document.body.addEventListener("htmx:configRequest", (e) => {
    if (e.detail.elt === bulkBar()) e.detail.parameters.ids = [...selected];
  });

  // ---- No browser suggestions from earlier entries, in any form ------------------------------
  const noSuggestions = (root) => root.querySelectorAll("form, input:not([type=password]), textarea")
    .forEach((el) => el.setAttribute("autocomplete", "off"));
  noSuggestions(document);
  document.body.addEventListener("htmx:load", (e) => noSuggestions(e.detail.elt.parentElement || document));

  // ---- "Copy from another campaign": tick contacts, or all at once ----------------------
  document.addEventListener("change", (e) => {
    const list = e.target.closest("[data-pick-list]");
    if (!list) return;
    const boxes = [...list.querySelectorAll("[name=ids]")];
    if (e.target.matches("[data-pick-all]")) boxes.forEach((b) => { b.checked = e.target.checked; });
    const n = boxes.filter((b) => b.checked).length;
    const all = list.querySelector("[data-pick-all]");
    all.checked = n === boxes.length;
    all.indeterminate = n > 0 && n < boxes.length;
    const add = document.querySelector("[data-pick-add]");
    add.disabled = n === 0;
    add.textContent = n ? `Add ${n} contact${n === 1 ? "" : "s"}` : "Add";
  });

  // ---- Keep an open panel in sync when its contact changes elsewhere (drag, undo, bulk) --
  let refreshTimer = null;
  document.body.addEventListener("contactsChanged", () => {
    clearTimeout(refreshTimer);
    refreshTimer = setTimeout(async () => {  // after closeDrawer had its chance to run
      const panel = drawerBody.querySelector("[data-refresh-url]");
      if (!drawerOpen() || !panel || isDirty(drawer) || typingInPanel()) return;
      const url = panel.dataset.refreshUrl;
      const res = await fetch(url, { headers: { "HX-Request": "true" } });
      const current = drawerBody.querySelector("[data-refresh-url]");
      const html = await res.text();
      if (!res.ok || !drawerOpen() || isDirty(drawer) || typingInPanel() || current?.dataset.refreshUrl !== url) return;
      const scroll = drawerBody.querySelector(".drawer-scroll")?.scrollTop || 0;
      const edits = takeEdits();
      drawerBody.innerHTML = html;
      htmx.process(drawerBody);
      paintAll();
      putEditsBack(edits);
      const scroller = drawerBody.querySelector(".drawer-scroll");
      if (scroller) scroller.scrollTop = scroll;
    }, 120);
  });

  // ---- Right-click menu on contact cards/rows ([data-ctx-contact]) ----------------------
  const menu = document.getElementById("context-menu");
  let menuReturnFocus = null;
  const menuItems = () => [...menu.querySelectorAll("[role=menuitem]")];
  function closeMenu(restoreFocus = false) {
    if (menu.hidden) return;
    menu.hidden = true;
    menu.innerHTML = "";
    if (restoreFocus && menuReturnFocus) menuReturnFocus.focus();
  }
  async function runAction(el, action) {
    const d = el.dataset;
    if (action === "open") { (el.matches("[hx-get]") ? el : el.querySelector("[hx-get]")).click(); return; }
    if (action.startsWith("move:")) {
      htmx.ajax("POST", document.getElementById("bulk-bar").getAttribute("hx-post"), {
        values: { action: "move", stage_id: action.slice(5), ids: [d.ctxEnrollment] }, swap: "none" });
      return;
    }
    const remove = action === "remove";
    const ok = await askConfirm({ dataset: remove
      ? { confirm: `Remove ${d.ctxName} from “${d.ctxCampaign}”? You can undo right after.`, confirmOk: "Remove" }
      : { confirm: `Delete ${d.ctxName} from every campaign? You can undo right after.`,
          confirmOk: "Delete contact" } });
    if (!ok) return;
    const url = remove ? `/enrollments/${d.ctxEnrollment}/remove` : `/contacts/${d.ctxContact}/archive`;
    htmx.ajax("POST", url, { swap: "none" });
  }
  function openMenu(el, x, y) {
    const items = [["open", "Open details", ""]];
    const stagesEl = document.getElementById("stages-data");
    if (el.dataset.ctxEnrollment && stagesEl && document.getElementById("bulk-bar")) {
      items.push(["heading", "Move to", ""]);
      for (const st of JSON.parse(stagesEl.textContent)) {
        if (String(st.id) !== el.dataset.stageId) items.push([`move:${st.id}`, st.name, "indent"]);
      }
      items.push(["separator"]);
    }
    if (el.dataset.ctxEnrollment) items.push(["remove", "Remove from campaign", ""]);
    items.push(["delete", "Delete contact", "danger"]);
    menu.innerHTML = "";
    const title = document.createElement("div");
    title.className = "context-title";
    title.textContent = el.dataset.ctxName;
    menu.appendChild(title);
    for (const [action, label, kind] of items) {
      if (action === "separator") { menu.appendChild(Object.assign(document.createElement("hr"), { className: "context-sep" })); continue; }
      if (action === "heading") { menu.appendChild(Object.assign(document.createElement("div"), { className: "context-heading", textContent: label })); continue; }
      const btn = document.createElement("button");
      btn.type = "button";
      btn.setAttribute("role", "menuitem");
      btn.className = `context-item ${kind}`;
      btn.textContent = label;
      btn.addEventListener("click", () => { closeMenu(); runAction(el, action); });
      menu.appendChild(btn);
    }
    menu.hidden = false;
    menuReturnFocus = el;
    // Keep the menu on screen
    const { width, height } = menu.getBoundingClientRect();
    menu.style.left = `${Math.min(x, innerWidth - width - 8)}px`;
    menu.style.top = `${Math.min(y, innerHeight - height - 8)}px`;
    menuItems()[0].focus();
  }
  document.addEventListener("contextmenu", (e) => {
    if (drag) { e.preventDefault(); return; }  // a touch long-press is starting a drag, not a menu
    const el = e.target.closest("[data-ctx-contact]");
    if (!el) { closeMenu(); return; }
    e.preventDefault();
    let { clientX: x, clientY: y } = e;
    if (!x && !y) { const r = el.getBoundingClientRect(); x = r.left + 20; y = r.bottom - 4; }  // keyboard menu key
    openMenu(el, x, y);
  });
  document.addEventListener("pointerdown", (e) => { if (!menu.contains(e.target)) closeMenu(); }, true);
  window.addEventListener("scroll", () => closeMenu(), true);
  window.addEventListener("resize", () => closeMenu());
  document.addEventListener("keydown", (e) => {
    if (menu.hidden) return;
    const items = menuItems();
    const i = items.indexOf(document.activeElement);
    if (e.key === "Escape" || e.key === "Tab") { e.preventDefault(); e.stopImmediatePropagation(); closeMenu(true); }
    else if (e.key === "ArrowDown") { e.preventDefault(); items[(i + 1) % items.length].focus(); }
    else if (e.key === "ArrowUp") { e.preventDefault(); items[(i - 1 + items.length) % items.length].focus(); }
  }, true);

  // ---- Fast data entry (form[data-enter-nav]) -------------------------------------------
  // Enter moves to the next field, Shift+Enter saves. In a textarea, plain Enter keeps adding a new line.
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Enter" || e.isComposing || e.ctrlKey || e.altKey || e.metaKey) return;
    const form = e.target.closest("form[data-enter-nav]");
    if (!form || !e.target.matches("input, select, textarea")) return;
    if (e.shiftKey) {
      e.preventDefault();
      form.requestSubmit();
      return;
    }
    if (e.target.matches("textarea")) return;
    e.preventDefault();
    const fields = [...form.querySelectorAll("input:not([type=hidden]):not([disabled]), select:not([disabled]), textarea:not([disabled])")];
    const next = fields[fields.indexOf(e.target) + 1];
    if (next) { next.focus(); next.select?.(); }
  });

  // Import mapping: grey out columns set to "Don't import" straight away.
  document.addEventListener("change", (e) => {
    if (e.target.matches(".map-table select")) e.target.closest("tr").classList.toggle("is-ignored", e.target.value === "ignore");
  });
  // Prevent double submits on slow actions (imports); re-enable when coming back via history.
  document.addEventListener("submit", (e) => {
    const form = e.target;
    if (!form.matches("form[data-submit-once]") || e.defaultPrevented) return;
    const buttons = [...form.elements].filter((b) => b.matches("button[type=submit], button:not([type])"));  // also those outside it
    setTimeout(() => buttons.forEach((b) => {
      b.disabled = true; b.classList.add("is-busy");
    }), 0);
  });
  window.addEventListener("pageshow", (e) => {
    if (e.persisted) document.querySelectorAll(".is-busy").forEach((b) => { b.disabled = false; b.classList.remove("is-busy"); });
  });

  // ---- Drag to reorder ------------------------------------------------------------------
  function initSortables(root = document) {
    if (!window.Sortable) return;
    root.querySelectorAll("[data-sortable]").forEach((list) => {
      if (list._sortable) return;
      list._sortable = Sortable.create(list, {
        handle: ".grip", animation: 150,
        onEnd: (evt) => {
          if (evt.oldIndex === evt.newIndex) return;
          const order = [...list.children].map((li) => li.dataset.id);
          htmx.ajax("POST", list.dataset.reorderUrl, {
            target: list.dataset.target, swap: "outerHTML", values: { order },
          });
        },
      });
    });
  }
  window.addEventListener("load", () => initSortables());
  document.body.addEventListener("htmx:afterSettle", (e) => initSortables(e.detail.elt.parentNode || document));

  // ---- Small menus (details[data-menu]): close on a choice, a click elsewhere or Esc --------
  document.addEventListener("click", (e) => {
    document.querySelectorAll("details[data-menu][open]").forEach((d) => {
      if (!d.contains(e.target) || e.target.closest(".menu-list")) d.open = false;
    });
  });
  document.addEventListener("keydown", (e) => {
    const open = document.querySelector("details[data-menu][open]");
    if (e.key !== "Escape" || !open) return;
    e.stopImmediatePropagation();
    open.open = false;
    open.querySelector("summary").focus();
  }, true);

  // ---- One hover highlight per list that glides from line to line ----------------------------
  const GLIDE_ITEMS = ".go, .person, .camps > li, .menu-list > *";
  document.addEventListener("pointerover", (e) => {
    const list = e.target.closest?.("[data-glide]");
    const item = list && e.target.closest(GLIDE_ITEMS);
    document.querySelectorAll(".glide").forEach((g) => { if (g._list !== list || !item) g.style.opacity = 0; });
    if (!item || e.pointerType === "touch") return;
    const host = list.matches("table") ? list.parentElement : list;
    let glide = host.querySelector(":scope > .glide");
    if (item.matches("[aria-current], .is-selected, .is-checked")) { if (glide) glide.style.opacity = 0; return; }
    if (!glide) {
      glide = Object.assign(document.createElement(host.matches("ul") ? "li" : "i"), { className: "glide" });
      glide.setAttribute("aria-hidden", "true");
      host.append(glide);
    }
    glide._list = list;
    const box = host.getBoundingClientRect(), r = item.getBoundingClientRect();
    const appearing = glide.style.opacity !== "1";
    if (appearing) glide.style.transition = "opacity 80ms";  // starts where the pointer is, then follows it
    Object.assign(glide.style, { width: `${r.width}px`, height: `${r.height}px`, opacity: 1,
      transform: `translate(${r.left - box.left}px, ${r.top - box.top + host.scrollTop}px)` });
    if (appearing) { void glide.offsetWidth; glide.style.transition = ""; }
  });
  document.documentElement.addEventListener("pointerleave", () => {
    document.querySelectorAll(".glide").forEach((g) => { g.style.opacity = 0; });
  });

  // ---- When the list changes, people slide to their new place -------------------------------
  let places = null;
  const listKey = () => { const f = filters(); return f ? [f.elements.stage.value, f.elements.q.value].join("|") : ""; };
  let shownKey = listKey();
  document.body.addEventListener("htmx:beforeSwap", (e) => {
    if (e.detail.target.id !== "rows") return;
    places = listKey() === shownKey && !matchMedia("(prefers-reduced-motion: reduce)").matches
      ? new Map([...document.querySelectorAll("#rows [data-drag-id]")].map((el) => [el.dataset.dragId, el.getBoundingClientRect().top + scrollY]))
      : null;
    shownKey = listKey();
  });
  document.body.addEventListener("htmx:afterSettle", (e) => {
    if (e.detail.target.id !== "rows" || !places) return;
    for (const el of document.querySelectorAll("#rows [data-drag-id]")) {
      const from = places.get(el.dataset.dragId), to = el.getBoundingClientRect().top + scrollY;
      if (from === undefined) el.animate([{ opacity: 0 }, { opacity: 1 }], 160);
      else if (Math.abs(from - to) > 1) el.animate([{ transform: `translateY(${from - to}px)` }, { transform: "none" }],
        { duration: 160, easing: "cubic-bezier(.2,.8,.2,1)" });
    }
    places = null;
  });

  // ---- A choice that shows one part of a form and leaves out the others ([data-shows]) ---------------
  document.addEventListener("change", (e) => {
    if (!e.target.matches("[data-shows]")) return;
    document.getElementsByName(e.target.name).forEach((radio) => {
      const part = document.getElementById(radio.dataset.shows);
      part.hidden = part.disabled = !radio.checked;
    });
  });

  // ---- Insert a [bracket] where the cursor is (campaign emails) -------------------------------------
  document.addEventListener("click", (e) => {
    const button = e.target.closest("[data-insert]");
    if (!button) return;
    const box = document.getElementById(button.dataset.into);
    box.focus();
    box.setRangeText(button.dataset.insert, box.selectionStart, box.selectionEnd, "end");
    box.dispatchEvent(new Event("input", { bubbles: true }));
  });

  // ---- Marked words in a text box (.hl): a copy of the text sits behind it and carries the colour -----
  // data-marks: [start, end] positions of the words only for this person. Without it: every [bracket].
  function paintMarks(box) {
    const area = box.querySelector("textarea"), back = box.querySelector("pre"), text = area.value;
    if (box.dataset.marks && !box._marks) { box._marks = JSON.parse(box.dataset.marks); box._text = text; }
    let marks = box._marks;
    if (marks && box._text !== text) {  // move the marks along with what was typed
      const old = box._text;
      let head = 0, tail = 0;
      while (head < old.length && head < text.length && old[head] === text[head]) head++;
      while (tail < old.length - head && tail < text.length - head && old[old.length - 1 - tail] === text[text.length - 1 - tail]) tail++;
      const end = old.length - tail, grown = text.length - old.length;
      marks = marks.map(([a, b]) => b <= head ? [a, b] : a >= end ? [a + grown, b + grown] : [Math.min(a, head), Math.max(b, end) + grown])
        .filter(([a, b]) => b > a);
      Object.assign(box, { _marks: marks, _text: text });
    }
    marks ??= [...text.matchAll(/\[[^\]\n]*\]/g)].map((m) => [m.index, m.index + m[0].length]);
    back.textContent = "";
    let at = 0;
    for (const [a, b] of marks) {
      back.append(text.slice(at, a), Object.assign(document.createElement("mark"), { textContent: text.slice(a, b) }));
      at = b;
    }
    back.append(text.slice(at) + "\n");
    back.scrollTop = area.scrollTop;
  }
  const paintAll = () => document.querySelectorAll(".hl").forEach(paintMarks);
  const repaint = (e) => { const box = e.target.closest?.(".hl"); if (box) paintMarks(box); };
  document.addEventListener("input", repaint);
  document.addEventListener("change", repaint);
  document.addEventListener("scroll", repaint, true);
  document.body.addEventListener("htmx:afterSettle", paintAll);
  paintAll();

  // ---- Email drafts ----------------------------------------------------------------------
  // "Open in Outlook": a mailto: link opens a new email in the default mail app (the new Outlook) with
  // recipient, subject and text filled in. Then tell Coldout the draft was used (also saves edits).
  const MAILTO_SAFE_LENGTH = 1900;  // longer links may get cut off by Windows or the mail app
  document.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-mail-app]");
    if (!btn || btn.dataset.busy) return;  // no double opening on a double click
    // Each button names its own form: the review card and the side panel can be open at the same time.
    const form = document.getElementById(btn.dataset.form || "draft-form");
    btn.dataset.busy = "1";
    const enc = (text) => encodeURIComponent(text.replace(/\r?\n/g, "\r\n"));
    const to = btn.dataset.to.replace(/[?&#%\s]/g, encodeURIComponent);  // keep "@" readable for mail apps
    const gmail = document.body.dataset.gmail;  // the Gmail address Coldout works from, if any
    const url = gmail
      ? "https://mail.google.com/mail/?" + ["authuser=" + encodeURIComponent(gmail), "view=cm", "fs=1",
        "to=" + encodeURIComponent(btn.dataset.to), "su=" + enc(form.elements.subject.value),
        "body=" + enc(form.elements.body.value)].join("&")
      : `mailto:${to}?subject=${enc(form.elements.subject.value)}&body=${enc(form.elements.body.value)}`;
    const link = Object.assign(document.createElement("a"), { href: url });
    if (gmail) Object.assign(link, { target: "_blank", rel: "noopener" });
    document.body.appendChild(link);
    link.click();
    link.remove();
    htmx.ajax("POST", btn.dataset.usedUrl, {
      target: btn.dataset.target || "#email-section", swap: "outerHTML", values: Object.fromEntries(new FormData(form)),
    }).finally(() => { delete btn.dataset.busy; }).then(() => {
      if (!gmail && url.length > MAILTO_SAFE_LENGTH) toast("This email is long. If the text looks cut off in Outlook, use “Copy text” and paste it instead.", "error");
    });
  });

  // Review screen: Ctrl+Enter = "Send" and go to the next (or "Open in Outlook") (works while typing in the email).
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Enter" || !e.ctrlKey || e.altKey || e.shiftKey || e.repeat) return;  // held key: once only
    if (e.target.closest("#drawer")) return;  // typing in the side panel is not the review card
    const open = document.querySelector("[data-review-open]");
    if (!open || document.getElementById("confirm-dialog").open) return;
    e.preventDefault();
    open.click();
  });

  // "Copy text": put the message on the clipboard, then tell Coldout the draft was used (also saves edits).
  document.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-copy-draft]");
    if (!btn) return;
    const form = document.getElementById(btn.dataset.form || "draft-form");
    const text = form.elements.body.value;
    let copied = false;
    try {
      await navigator.clipboard.writeText(text);
      copied = true;
    } catch (_) {  // clipboard API blocked: fall back to the classic copy command on a hidden field
      const tmp = Object.assign(document.createElement("textarea"), { value: text });
      tmp.style.cssText = "position:fixed;opacity:0;top:0;left:0";
      document.body.appendChild(tmp);
      tmp.select();
      try { copied = document.execCommand("copy"); } catch (_) { copied = false; }
      tmp.remove();
      btn.focus();
    }
    if (!copied) {
      toast("Couldn't copy. Select the text and press Ctrl+C instead.", "error");
      return;
    }
    htmx.ajax("POST", btn.dataset.copiedUrl, {
      target: "#email-section", swap: "outerHTML", values: Object.fromEntries(new FormData(form)),
    });
  });

  // ---- Keyboard shortcuts ---------------------------------------------------------------
  document.addEventListener("keydown", (e) => {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.target.closest("input, textarea, select, [contenteditable]")) return;
    if (document.getElementById("confirm-dialog").open) return;
    const focusTarget = document.querySelector(`[data-shortcut-focus="${e.key}"]`);
    if (focusTarget) { e.preventDefault(); focusTarget.focus(); focusTarget.select?.(); return; }
    const link = document.querySelector(`[data-shortcut="${e.key.toLowerCase()}"]`);
    if (link) { e.preventDefault(); link.click(); }
  });
})();
