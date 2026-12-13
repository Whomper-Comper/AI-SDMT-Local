"use strict";
/* Discord Archive GUI: vanilla JS, no build step. All text is inserted with textContent (no innerHTML). */

const $ = (sel, el = document) => el.querySelector(sel);
function h(tag, attrs = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === false || v == null) continue;
    if (k === "class") e.className = v;
    else if (k === "on") for (const [ev, fn] of Object.entries(v)) e.addEventListener(ev, fn);
    else if (k in e && k !== "list") e[k] = v;
    else e.setAttribute(k, v);
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid == null || kid === false) continue;
    e.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
  }
  return e;
}
const fmt = n => Number(n || 0).toLocaleString("en-US");
const fmtTime = t => (t || "").replace("T", " ").replace(/([+-]\d\d:\d\d|Z)$/, "").slice(0, 16);

async function api(path, opts = {}) {
  const init = { method: opts.method || "GET", headers: {} };
  if (opts.body !== undefined && !(opts.body instanceof FormData)) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(opts.body);
  } else if (opts.body) init.body = opts.body;
  const res = await fetch(path, init);
  if (!res.ok) {
    let detail = res.statusText;
    try { detail = (await res.json()).detail || detail; } catch (_) {}
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return res.json();
}
const qs = obj => Object.entries(obj)
  .filter(([, v]) => v !== "" && v != null && v !== false && !(Array.isArray(v) && !v.length))
  .map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(Array.isArray(v) ? v.join(",") : v)}`).join("&");

const S = {
  tab: "chats", railQuery: "", channels: [], checked: new Set(), focusChannel: null,
  userFocus: null, userFocusName: "", users: { items: [], page: 1, total: 0 }, userFlag: "",
  collections: [], collection: null, tags: [], tag: null,
  filters: { q: "", date_from: "", date_to: "", replies_only: false, attachments_only: false, starred_only: false, excluded: "any" },
  sort: "asc", page: 1, data: null, selected: new Set(), allMatching: false,
  inspectId: null, context: null, stats: null, presets: null, watching: new Set(),
};

/* ---------- scope & query ---------- */
function scope() {
  const channels = S.checked.size ? [...S.checked] : (S.focusChannel ? [S.focusChannel] : []);
  return { channel_ids: channels, author_ids: S.userFocus ? [S.userFocus] : [],
           collection_id: S.collection, tag_id: S.tag };
}
function currentFilters() { return { ...scope(), ...S.filters }; }

function renderScope() {
  const bar = $("#scopebar");
  bar.replaceChildren();
  const chip = (label, clear) => h("span", { class: "chip" }, label, h("button", { title: "clear", on: { click: clear } }, "×"));
  const sc = scope();
  if (sc.channel_ids.length) {
    const names = sc.channel_ids.map(id => (S.channels.find(c => c.id === id) || { name: id }).name);
    bar.append(chip(`CHATS: ${names.length > 2 ? names.length + " selected" : names.join(", ")}`,
      () => { S.checked.clear(); S.focusChannel = null; refreshAll(); }));
  }
  if (S.userFocus) bar.append(chip(`USER: ${S.userFocusName || S.userFocus}`, () => { S.userFocus = null; refreshAll(); }));
  if (S.collection) bar.append(chip(`SET: ${(S.collections.find(c => c.id === S.collection) || {}).name || S.collection}`,
    () => { S.collection = null; refreshAll(); }));
  if (S.tag) bar.append(chip(`TAG: ${(S.tags.find(t => t.id === S.tag) || {}).name || S.tag}`, () => { S.tag = null; refreshAll(); }));
}

/* ---------- messages ---------- */
function highlight(text, q) {
  const words = (q || "").match(/\w{2,}/g);
  if (!words) return [text];
  const re = new RegExp("(" + words.map(w => w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|") + ")", "gi");
  return text.split(re).map((part, i) => (i % 2 ? h("mark", {}, part) : part));
}
const isExcluded = m => m.excluded || m.inherited_excluded;

function messageRow(m, anchor) {
  const meta = h("div", { class: "meta" },
    h("span", { class: "author", on: { click: e => { e.stopPropagation(); focusUser(m.author_id, m.display_name); } } }, m.display_name || m.author_id),
    h("span", { class: "ts mono" }, fmtTime(m.timestamp)),
    m.starred ? h("span", { class: "badge white" }, "STAR") : null,
    (m.reply_to || m.reply_excerpt) ? h("span", { class: "badge" }, "REPLY") : null,
    m.has_attachments ? h("span", { class: "badge" }, "FILE") : null,
    isExcluded(m) ? h("span", { class: "badge red" }, "EXCLUDED") : null,
    (m.tags || []).map(t => h("span", { class: "badge" }, "#" + t)));
  const reply = (m.reply_excerpt || m.reply_author)
    ? h("div", { class: "reply" }, "↪ ", m.reply_author ? m.reply_author + ": " : "", m.reply_excerpt || "") : null;
  const atts = m.attachments && m.attachments.length
    ? h("div", { class: "atts" }, m.attachments.map(a => h("span", {}, "▫ " + (a.name || "file") + "  "))) : null;
  return h("div", { class: "msg" + (m.rid === S.inspectId ? " active" : "") + (isExcluded(m) ? " excluded" : "") + (anchor ? " anchor" : ""),
      "data-rid": m.rid, on: { click: () => openInspector(m.rid) } },
    h("input", { type: "checkbox", checked: S.selected.has(m.rid),
      on: { click: e => { e.stopPropagation(); toggleSelect(m.rid, e.target.checked); } } }),
    h("div", { class: "body" }, meta, reply, h("div", { class: "text" }, highlight(m.text || "", S.filters.q)), atts));
}

async function loadMessages() {
  const list = $("#messages");
  if (S.context) { renderContext(); return; }
  try {
    S.data = await api("/api/messages?" + qs({ ...currentFilters(), sort: S.sort, page: S.page, page_size: 100 }));
  } catch (e) { list.replaceChildren(h("div", { class: "empty err" }, e.message)); return; }
  list.replaceChildren(...(S.data.items.length ? S.data.items.map(m => messageRow(m)) : [h("div", { class: "empty" }, "NO MESSAGES MATCH")]));
  list.scrollTop = 0;
  renderPager(); renderBulk();
}

function renderPager() {
  const p = $("#pager");
  p.replaceChildren();
  if (S.context || !S.data) return;
  const d = S.data;
  const jump = h("input", { type: "number", min: 1, max: d.pages, value: d.page,
    on: { keydown: e => { if (e.key === "Enter") { S.page = Math.min(d.pages, Math.max(1, +e.target.value || 1)); loadMessages(); } } } });
  p.append(h("button", { disabled: d.page <= 1, on: { click: () => { S.page = 1; loadMessages(); } } }, "FIRST"),
    h("button", { disabled: d.page <= 1, on: { click: () => { S.page--; loadMessages(); } } }, "PREV"),
    h("span", { class: "mono" }, "PAGE "), jump, h("span", { class: "mono" }, `/ ${fmt(d.pages)}  ·  ${fmt(d.total)} MESSAGES`),
    h("button", { disabled: d.page >= d.pages, on: { click: () => { S.page++; loadMessages(); } } }, "NEXT"),
    h("button", { disabled: d.page >= d.pages, on: { click: () => { S.page = d.pages; loadMessages(); } } }, "LAST"));
}

async function renderContext() {
  const list = $("#messages");
  const ctx = await api(`/api/messages/${S.context}/context?radius=20`);
  list.replaceChildren(h("div", { class: "sec row" }, h("span", { class: "mono" }, "CONTEXT VIEW"),
    h("button", { on: { click: () => { S.context = null; loadMessages(); } } }, "BACK TO LIST")),
    ...ctx.items.map(m => messageRow(m, m.rid === ctx.anchor)));
  $("#pager").replaceChildren();
  const anchor = list.querySelector(".anchor");
  if (anchor) anchor.scrollIntoView({ block: "center" });
}

/* ---------- selection & bulk ---------- */
function toggleSelect(rid, on) { on ? S.selected.add(rid) : S.selected.delete(rid); S.allMatching = false; renderBulk(); }
function renderBulk() {
  const bar = $("#bulkbar");
  const n = S.selected.size;
  if (!n && !S.allMatching) { bar.hidden = true; return; }
  bar.hidden = false;
  bar.replaceChildren();
  const total = S.data ? S.data.total : 0;
  const target = () => S.allMatching ? { filters: currentFilters() } : { rids: [...S.selected] };
  const run = async (action, value) => {
    const r = await api("/api/messages/bulk", { method: "POST", body: { action, value, ...target() } });
    setStatus(`${action.toUpperCase()}: ${fmt(r.changed)} CHANGED`);
    S.selected.clear(); S.allMatching = false; await refreshAll(false);
  };
  const tagSel = h("select", {}, h("option", { value: "" }, "TAG…"), S.tags.map(t => h("option", { value: t.id }, t.name)));
  tagSel.addEventListener("change", () => { if (tagSel.value) run("tag", +tagSel.value); });
  const setSel = h("select", {}, h("option", { value: "" }, "ADD TO SET…"), S.collections.map(c => h("option", { value: c.id }, c.name)));
  setSel.addEventListener("change", () => { if (setSel.value) run("add_to_collection", +setSel.value); });
  bar.append(...[h("b", { class: "mono" }, S.allMatching ? `ALL ${fmt(total)} MATCHING` : `${fmt(n)} SELECTED`),
    total > 0 && !S.allMatching ? h("button", { class: "tiny", on: { click: () => { S.allMatching = true; renderBulk(); } } }, `SELECT ALL ${fmt(total)} MATCHING`) : null,
    h("button", { on: { click: () => run("star") } }, "STAR"), h("button", { on: { click: () => run("unstar") } }, "UNSTAR"),
    h("button", { class: "danger", on: { click: () => run("exclude") } }, "EXCLUDE"), h("button", { on: { click: () => run("include") } }, "INCLUDE"),
    tagSel, setSel, h("button", { on: { click: () => { S.selected.clear(); S.allMatching = false; loadMessages(); } } }, "CLEAR")].filter(Boolean));
}

/* ---------- inspector ---------- */
async function openInspector(rid) {
  S.inspectId = rid;
  document.querySelectorAll(".msg").forEach(el => el.classList.toggle("active", +el.dataset.rid === rid));
  const box = $("#inspector");
  let m;
  try { m = await api(`/api/messages/${rid}`); } catch (e) { box.replaceChildren(h("div", { class: "empty err" }, e.message)); return; }
  const refresh = async () => { await openInspector(rid); await loadMessages(); };
  const act = (action, value) => async () => { await api("/api/messages/bulk", { method: "POST", body: { action, rids: [rid], value } }); refresh(); };
  const tagRow = h("div", { class: "row" }, S.tags.length ? S.tags.map(t => {
    const on = m.tags.includes(t.name);
    return h("button", { class: "tiny" + (on ? " on" : ""), on: { click: act(on ? "untag" : "tag", t.id) } }, "#" + t.name);
  }) : h("span", { class: "hint" }, "No tags yet. Create one in the TAGS tab."));
  const setSel = h("select", {}, h("option", { value: "" }, "ADD TO SET…"), S.collections.map(c => h("option", { value: c.id }, c.name)));
  setSel.addEventListener("change", () => { if (setSel.value) act("add_to_collection", +setSel.value)(); });
  const att = m.attachments.length ? h("div", { class: "box" }, m.attachments.map(a => h("div", {}, a.location ? h("a", { href: a.location, target: "_blank", rel: "noreferrer" }, a.name || a.location) : (a.name || "file")))) : null;
  box.replaceChildren(...[
    h("div", { class: "sec" }, h("h4", {}, "MESSAGE"), h("div", { class: "box" }, m.text || "(empty)")),
    h("div", { class: "sec row" },
      h("button", { class: m.starred ? "on" : "", on: { click: act(m.starred ? "unstar" : "star") } }, m.starred ? "STARRED" : "STAR"),
      h("button", { class: m.excluded ? "danger" : "", on: { click: act(m.excluded ? "include" : "exclude") } }, m.excluded ? "EXCLUDED: RESTORE" : "EXCLUDE"),
      h("button", { on: { click: () => { S.context = rid; loadMessages(); } } }, "VIEW CONTEXT"), setSel),
    h("div", { class: "sec" }, h("h4", {}, "TAGS"), tagRow),
    m.parent ? h("div", { class: "sec" }, h("h4", {}, "REPLIES TO"), h("div", { class: "box" },
      h("b", {}, (m.parent.display_name || m.parent.author_id) + ": "), m.parent.text)) : null,
    att ? h("div", { class: "sec" }, h("h4", {}, "ATTACHMENTS"), att) : null,
    h("div", { class: "sec" }, h("h4", {}, "TRAINING PREVIEW (SCRUBBED)"), h("div", { class: "box mono" }, m.scrubbed_preview || "(too short, skipped)")),
    h("div", { class: "sec" }, h("h4", {}, "DETAILS"), h("div", { class: "kv" },
      ...[["msg id", m.msg_id], ["channel", m.channel_id], ["author", m.author_id], ["name", m.display_name], ["username", m.username],
        ["time", m.timestamp], ["edited", m.edited_at], ["reply to", m.reply_to], ["format", m.fidelity], ["row", m.rid]]
        .filter(([, v]) => v != null && v !== "").flatMap(([k, v]) => [h("span", {}, k), h("span", {}, String(v))])))
  ].filter(Boolean));
}

/* ---------- rail ---------- */
function setActiveTab(tab) {
  S.tab = tab;
  document.querySelectorAll("#tabs button").forEach(b => b.classList.toggle("active", b.dataset.tab === tab));
  S.railQuery = ""; $("#rail-search").value = "";
  renderRail();
}
async function renderRail() {
  const list = $("#rail-list"), actions = $("#rail-actions");
  actions.replaceChildren();
  list.replaceChildren();
  if (S.tab === "chats") {
    S.channels = await api("/api/channels?" + qs({ q: S.railQuery }));
    list.replaceChildren(...(S.channels.length ? S.channels.map(c => h("div", {
      class: "item" + ((S.focusChannel === c.id && !S.checked.size) || S.checked.has(c.id) ? " active" : "") + (c.excluded ? " off" : ""),
      title: `${c.id}\n${c.category || ""}`, on: { click: () => { S.checked.clear(); S.focusChannel = S.focusChannel === c.id ? null : c.id; S.page = 1; refreshAll(false); } } },
      h("input", { type: "checkbox", checked: S.checked.has(c.id), title: "multi-select for training",
        on: { click: e => { e.stopPropagation(); if (e.target.checked) { S.checked.add(c.id); if (S.focusChannel) { S.checked.add(S.focusChannel); S.focusChannel = null; } } else S.checked.delete(c.id); S.page = 1; refreshAll(false); } } }),
      h("span", { class: "name" }, c.name || c.id), h("span", { class: "count" }, fmt(c.message_count)),
      h("button", { class: "tiny" + (c.excluded ? " danger" : ""), title: "exclude chat from training",
        on: { click: async e => { e.stopPropagation(); await api(`/api/channels/${encodeURIComponent(c.id)}`, { method: "PATCH", body: { excluded: !c.excluded } }); refreshAll(false); } } }, "EX")))
      : [h("div", { class: "empty" }, "NO CHATS YET. USE IMPORT.")]));
  } else if (S.tab === "users") {
    const d = await api("/api/users?" + qs({ q: S.railQuery, page: 1, page_size: 150, flag: S.userFlag }));
    S.users = d;
    const flagSel = h("select", { title: "filter" }, ["", "allowlisted", "excluded"].map(v => h("option", { value: v, selected: v === S.userFlag }, v ? v.toUpperCase() : "ALL")));
    flagSel.addEventListener("change", () => { S.userFlag = flagSel.value; renderRail(); });
    actions.append(flagSel);
    list.replaceChildren(...d.items.map(u => h("div", {
      class: "item" + (S.userFocus === u.user_id ? " active" : "") + (u.excluded ? " off" : ""), title: u.user_id,
      on: { click: () => focusUser(S.userFocus === u.user_id ? null : u.user_id, u.display_name) } },
      h("span", { class: "name" }, u.display_name || u.user_id), h("span", { class: "count" }, fmt(u.message_count)),
      h("span", { class: "flags" },
        h("button", { class: "tiny" + (u.allowlisted ? " on" : ""), title: "allowlist: only allowlisted users when training from allowlist",
          on: { click: async e => { e.stopPropagation(); await api(`/api/users/${encodeURIComponent(u.user_id)}`, { method: "PATCH", body: { allowlisted: !u.allowlisted } }); renderRail(); } } }, "OK"),
        h("button", { class: "tiny" + (u.excluded ? " danger" : ""), title: "exclude this user from training",
          on: { click: async e => { e.stopPropagation(); await api(`/api/users/${encodeURIComponent(u.user_id)}`, { method: "PATCH", body: { excluded: !u.excluded } }); renderRail(); loadMessages(); } } }, "EX")))));
    if (d.total > d.items.length) list.append(h("div", { class: "more hint" }, `SHOWING ${d.items.length} OF ${fmt(d.total)}. SEARCH TO NARROW.`));
  } else if (S.tab === "collections") {
    S.collections = await api("/api/collections");
    actions.append(h("button", { on: { click: () => promptName("NEW SET", "name for this training set", async name => { await api("/api/collections", { method: "POST", body: { name } }); renderRail(); }) } }, "+ NEW"));
    list.replaceChildren(...(S.collections.length ? S.collections.map(c => h("div", { class: "item" + (S.collection === c.id ? " active" : ""),
      title: c.items.map(i => `${i.mode} ${i.item_type} ${i.item_id}`).join("\n"),
      on: { click: () => { S.collection = S.collection === c.id ? null : c.id; S.page = 1; refreshAll(false); } } },
      h("span", { class: "name" }, c.name), h("span", { class: "count" }, fmt(c.message_count)),
      h("span", { class: "flags" },
        h("button", { class: "tiny", title: "add checked chats / focused user to this set", on: { click: async e => { e.stopPropagation(); await addScopeToCollection(c.id); } } }, "+SEL"),
        h("button", { class: "tiny danger", on: { click: async e => { e.stopPropagation(); if (confirm(`Delete set "${c.name}"?`)) { await api(`/api/collections/${c.id}`, { method: "DELETE" }); if (S.collection === c.id) S.collection = null; refreshAll(false); } } } }, "DEL"))))
      : [h("div", { class: "empty" }, "SETS GROUP CHATS, USERS OR MESSAGES FOR TRAINING")]));
  } else {
    S.tags = await api("/api/tags");
    actions.append(h("button", { on: { click: () => promptName("NEW TAG", "tag name", async name => { await api("/api/tags", { method: "POST", body: { name } }); renderRail(); }) } }, "+ NEW"));
    list.replaceChildren(...(S.tags.length ? S.tags.map(t => h("div", { class: "item" + (S.tag === t.id ? " active" : ""),
      on: { click: () => { S.tag = S.tag === t.id ? null : t.id; S.page = 1; refreshAll(false); } } },
      h("span", { class: "name" }, "#" + t.name), h("span", { class: "count" }, `${fmt(t.messages)}m ${fmt(t.channels)}c`),
      h("button", { class: "tiny danger", on: { click: async e => { e.stopPropagation(); if (confirm(`Delete tag "${t.name}"?`)) { await api(`/api/tags/${t.id}`, { method: "DELETE" }); if (S.tag === t.id) S.tag = null; refreshAll(false); } } } }, "DEL")))
      : [h("div", { class: "empty" }, "NO TAGS. CREATE ONE, THEN TAG MESSAGES OR CHATS.")]));
  }
}
function focusUser(id, name) { S.userFocus = id; S.userFocusName = name || ""; S.page = 1; refreshAll(false); }
async function addScopeToCollection(cid) {
  const sc = scope();
  const adds = [...sc.channel_ids.map(id => ["channel", id]), ...sc.author_ids.map(id => ["user", id])];
  if (!adds.length) { setStatus("SELECT CHATS OR A USER FIRST"); return; }
  for (const [item_type, item_id] of adds) await api(`/api/collections/${cid}/items`, { method: "POST", body: { item_type, item_id } });
  setStatus(`ADDED ${adds.length} ITEM(S) TO SET`); renderRail();
}

/* ---------- modals ---------- */
function openModal(title, content, footer) {
  closeModal();
  const root = $("#modal-root");
  const modal = h("div", { class: "modal" }, h("header", {}, title, h("button", { on: { click: closeModal } }, "✕")),
    h("div", { class: "content" }, content), footer ? h("footer", {}, footer) : null);
  root.append(h("div", { class: "scrim", on: { mousedown: e => { if (e.target.classList.contains("scrim")) closeModal(); } } }, modal));
  const first = modal.querySelector("input[type=text], input:not([type=file])"); if (first) first.focus();
  return modal;
}
function closeModal() { $("#modal-root").replaceChildren(); }
function promptName(title, placeholder, onOk) {
  const input = h("input", { type: "text", placeholder });
  const ok = async () => { if (input.value.trim()) { try { await onOk(input.value.trim()); closeModal(); } catch (e) { setStatus(e.message); } } };
  input.addEventListener("keydown", e => { if (e.key === "Enter") ok(); });
  openModal(title, [input], [h("button", { on: { click: closeModal } }, "CANCEL"), h("button", { class: "primary", on: { click: ok } }, "CREATE")]);
}

function openImport() {
  const pathInput = h("input", { type: "text", value: S.stats ? S.stats.paths.by_user : "", placeholder: "C:\\path\\to\\archive.html or a folder" });
  const drop = h("div", { class: "drop" }, "DROP .html .json .jsonl .ndjson .md .gz FILES HERE OR CLICK TO CHOOSE");
  const picker = h("input", { type: "file", multiple: true, hidden: true, accept: ".html,.htm,.json,.jsonl,.ndjson,.md,.gz" });
  const upload = async files => {
    if (!files.length) return;
    const fd = new FormData(); [...files].forEach(f => fd.append("files", f));
    try { const r = await api("/api/import/upload", { method: "POST", body: fd }); watchJob(r.job_id); closeModal(); } catch (e) { setStatus(e.message); }
  };
  drop.addEventListener("click", () => picker.click());
  picker.addEventListener("change", () => upload(picker.files));
  drop.addEventListener("dragover", e => { e.preventDefault(); drop.classList.add("over"); });
  drop.addEventListener("dragleave", () => drop.classList.remove("over"));
  drop.addEventListener("drop", e => { e.preventDefault(); drop.classList.remove("over"); upload(e.dataTransfer.files); });
  const go = async () => {
    try { const r = await api("/api/import/path", { method: "POST", body: { path: pathInput.value } }); watchJob(r.job_id); closeModal(); } catch (e) { setStatus(e.message); }
  };
  openModal("IMPORT CHATS", [
    h("div", { class: "hint" }, "Index a file or folder from disk. Supports Discord-Archiver HTML (new and old), converter JSON, Markdown and per-user JSONL. Already-indexed messages are skipped."),
    h("div", { class: "field" }, h("label", {}, "PATH"), pathInput), drop, picker],
    [h("button", { on: { click: closeModal } }, "CANCEL"), h("button", { class: "primary", on: { click: go } }, "INDEX PATH")]);
}

async function openExports() {
  const list = await api("/api/colab/exports");
  const rows = list.length ? list.map(e => h("div", { class: "result" },
    h("div", { class: "row" }, h("b", { class: "mono" }, e.name), h("span", { class: "spacer" }), h("span", { class: "hint mono" }, e.created_at)),
    h("div", { class: "hint mono" }, `${e.model_id} · ${e.gpu_preset} · ${fmt(e.train_count)} train / ${fmt(e.val_count)} val (${e.mode})`),
    h("div", { class: "hint mono" }, e.output_dir),
    e.drive_dir ? h("div", { class: "hint mono" }, "DRIVE: " + e.drive_dir) : null,
    h("div", { class: "row" },
      h("a", { href: `/api/colab/exports/${e.id}/download/notebook` }, "NOTEBOOK (.ipynb)"),
      h("a", { href: `/api/colab/exports/${e.id}/download/zip` }, "DATA ZIP"),
      h("button", { class: "tiny", on: { click: () => api(`/api/colab/exports/${e.id}/open-folder`, { method: "POST" }) } }, "OPEN FOLDER"),
      h("a", { href: "https://colab.research.google.com/", target: "_blank", rel: "noreferrer" }, "COLAB"))))
    : [h("div", { class: "empty" }, "NO COLAB EXPORTS YET. CLICK TRAIN IN COLAB TO BUILD ONE.")];
  openModal("COLAB EXPORT HISTORY", rows, [h("button", { on: { click: closeModal } }, "CLOSE")]);
}

function openArchiverInfo() {
  const root = S.stats ? S.stats.paths.root : "";
  const extDir = root ? root + "\\tools\\discord-archiver" : "tools\\discord-archiver";
  const rawDir = S.stats ? S.stats.paths.raw : "data\\raw";
  openModal("DISCORD ARCHIVER EXTENSION (v2.1)", [
    h("div", { class: "hint" }, "Uses Whomper-Comper/Discord-Archiver v2.1 (Rust/WASM workspace, parallel Web Worker exports, resumable adaptive collection, compact/.gz exports, and optional Vencord desktop companion)."),
    h("div", { class: "field" }, h("label", {}, "EXTENSION"), h("div", { class: "box mono" }, extDir)),
    h("div", { class: "field" }, h("label", {}, "DROP FOLDER"), h("div", { class: "box mono" }, rawDir)),
    h("div", { class: "box" },
      "1. Open chrome://extensions or edge://extensions and enable Developer mode.\n" +
      "2. Click 'Load unpacked' and select the EXTENSION folder above.\n" +
      "3. Open a Discord channel, click Discord Archiver -> Open archive workspace.\n" +
      "4. Export Compact JSON (or JSONL / .gz) and drop into DROP FOLDER or IMPORT."),
    h("div", { class: "hint err" }, "WARNING: Automating a Discord user account violates Discord ToS and risks account suspension. Archive sparingly and only chats you have permission to use.")],
    [h("button", { on: { click: closeModal } }, "CLOSE"), h("button", { class: "primary", on: { click: () => { closeModal(); openImport(); } } }, "OPEN IMPORT")]);
}

async function openColab() {
  if (!S.presets) S.presets = await api("/api/presets");
  const sc = scope();
  const names = sc.channel_ids.map(id => (S.channels.find(c => c.id === id) || { name: id }).name);
  const scopeText = [names.length ? `${names.length} chat(s)` : "ALL chats",
    S.collection ? `set "${(S.collections.find(c => c.id === S.collection) || {}).name}"` : null,
    S.tag ? `tag "${(S.tags.find(t => t.id === S.tag) || {}).name}"` : null].filter(Boolean).join(" + ");
  const f = {};
  const text = (key, value = "", ph = "") => (f[key] = h("input", { type: "text", value, placeholder: ph }));
  const num = (key, value, step = "any", min = 0) => (f[key] = h("input", { type: "number", value, step, min }));
  const sel = (key, options, value) => (f[key] = h("select", {}, options.map(([v, l]) => h("option", { value: v, selected: v === value }, l))));
  const field = (label, el, hint) => h("div", { class: "field" }, h("label", {}, label), h("div", {}, el, hint ? h("div", { class: "hint" }, hint) : null));
  const preset = sel("gpu_preset", Object.entries(S.presets.presets).map(([k, p]) => [k, p.label]), "colab_t4");
  const model = h("select", {});
  const fillModels = () => {
    const key = preset.value;
    model.replaceChildren(...S.presets.presets[key].models.map(m => h("option", { value: m, selected: m === S.presets.defaults[key] }, m)));
  };
  preset.addEventListener("change", fillModels); fillModels();
  f.model_id = model;
  const starred = h("input", { type: "checkbox" }), respectEx = h("input", { type: "checkbox", checked: true });
  const target = h("input", { type: "checkbox", checked: !!S.userFocus });
  const result = h("div", {});
  const run = async () => {
    const body = {
      name: f.name.value || "discord_run", channel_ids: sc.channel_ids, collection_id: sc.collection_id || null, tag_ids: sc.tag_id ? [sc.tag_id] : [],
      target_user_id: target.checked && S.userFocus ? S.userFocus : null, starred_only: starred.checked,
      mode: f.mode.value, validation_percent: +f.validation_percent.value, epochs: +f.epochs.value || 1, gpu_preset: preset.value, model_id: model.value,
      transfer_mode: f.transfer_mode.value, drive_dir: f.drive_dir.value.trim() || null, date_from: S.filters.date_from || null, date_to: S.filters.date_to || null,
    };
    if (sc.author_ids.length && !target.checked) body.allow_user_ids = sc.author_ids;
    result.replaceChildren(h("div", { class: "hint" }, "BUILDING DATASET AND NOTEBOOK…"));
    try {
      const r = await api("/api/colab/export", { method: "POST", body });
      const job = await waitJob(r.job_id, j => result.replaceChildren(h("div", { class: "hint mono" }, j.progress.message || "WORKING…")));
      if (job.status === "error") { result.replaceChildren(h("div", { class: "err" }, job.error)); return; }
      const out = job.result, exp = (await api("/api/colab/exports"))[0];
      result.replaceChildren(h("div", { class: "result" },
        h("b", {}, `READY: ${fmt(out.stats.train)} TRAIN / ${fmt(out.stats.validation)} VALIDATION PAIRS`),
        h("div", { class: "hint mono" }, out.output_dir), out.drive_dir ? h("div", { class: "hint mono" }, "Drive copy: " + out.drive_dir) : null,
        h("div", { class: "row" },
          h("a", { href: `/api/colab/exports/${exp.id}/download/notebook` }, "DOWNLOAD NOTEBOOK (.ipynb)"),
          h("a", { href: `/api/colab/exports/${exp.id}/download/zip` }, "DOWNLOAD DATA ZIP"),
          h("button", { class: "tiny", on: { click: () => api(`/api/colab/exports/${exp.id}/open-folder`, { method: "POST" }) } }, "OPEN FOLDER"),
          h("a", { href: "https://colab.research.google.com/", target: "_blank", rel: "noreferrer" }, "OPEN COLAB"))));
      refreshStats();
    } catch (e) { result.replaceChildren(h("div", { class: "err" }, e.message)); }
  };
  openModal("TRAIN IN GOOGLE COLAB", [
    h("div", { class: "hint" }, `Scope: ${scopeText}${S.userFocus ? ` · user "${S.userFocusName || S.userFocus}"` : ""}. Change the scope in the left rail first. Excluded chats, users and messages are skipped.`),
    field("RUN NAME", text("name", "my_chat_model")),
    field("PAIRING", sel("mode", [["hybrid", "HYBRID (replies + nearby)"], ["reply", "REPLIES ONLY (most accurate)"], ["adjacent", "ADJACENT ONLY"]], "hybrid")),
    S.userFocus ? field("TARGET USER", h("label", { class: "chk" }, target, `learn only ${S.userFocusName || S.userFocus}'s replies`), "Unchecked: use only this user's messages as an allowlist.") : null,
    field("STARRED ONLY", h("label", { class: "chk" }, starred, "train only on starred replies")),
    field("GPU", preset), field("BASE MODEL", model),
    field("EPOCHS", num("epochs", 1, "0.1", 0.1)), field("VALIDATION %", num("validation_percent", 5, "1", 0)),
    field("DATA TRANSFER", sel("transfer_mode", [["drive", "GOOGLE DRIVE (recommended)"], ["upload", "UPLOAD ZIP IN COLAB"]], "drive")),
    field("DRIVE FOLDER", text("drive_dir", "", "optional: G:\\My Drive\\discord_ai_trainer"), "Local Google Drive Desktop folder. The bundle is copied to <folder>\\<run name>."),
    result],
    [h("button", { on: { click: closeModal } }, "CLOSE"), h("button", { class: "primary", on: { click: run } }, "BUILD NOTEBOOK + DATASET")]);
}

/* ---------- jobs & status ---------- */
function setStatus(text, pct) {
  $("#status-text").textContent = text;
  $("#status-bar i").style.width = pct == null ? "0" : `${Math.max(0, Math.min(100, pct))}%`;
}
function waitJob(id, onTick) {
  return new Promise(resolve => {
    const tick = async () => {
      const job = await api(`/api/jobs/${id}`);
      if (onTick) onTick(job);
      if (job.status === "running") setTimeout(tick, 600); else resolve(job);
    };
    tick();
  });
}
async function watchJob(id) {
  const job = await waitJob(id, j => {
    const p = j.progress || {};
    if (p.files_total) setStatus(`${j.label.toUpperCase()}: ${fmt(p.files_done)}/${fmt(p.files_total)} FILES · ${fmt(p.messages_inserted)} NEW MESSAGES`, 100 * p.files_done / p.files_total);
    else setStatus(`${j.label.toUpperCase()}: ${p.message || "WORKING"}`);
  });
  if (job.status === "error") setStatus("ERROR: " + job.error);
  else { const r = job.result || {}; setStatus(`DONE: ${fmt(r.messages_inserted || 0)} NEW MESSAGES${r.errors && r.errors.length ? ` · ${r.errors.length} FILE ERRORS` : ""}`, 100); }
  S.page = 1; await refreshAll();
}

/* ---------- stats & banner ---------- */
async function refreshStats() {
  S.stats = await api("/api/stats");
  const s = S.stats;
  $("#metrics").replaceChildren(...[["CHATS", s.channels], ["USERS", s.users], ["MESSAGES", s.messages], ["STARRED", s.starred], ["SETS", s.collections], ["EXPORTS", s.exports]]
    .map(([k, v]) => h("span", {}, k + " ", h("b", {}, fmt(v)))));
  const banner = $("#banner"), p = s.pending_import || {};
  const total = (p.by_user || 0) + (p.raw || 0);
  if (!total) { banner.hidden = true; return; }
  banner.hidden = false;
  const label = p.by_user ? `${fmt(p.by_user)} extracted user files in data/by_user are not indexed yet.` : `${fmt(p.raw)} new archive files in data/raw are not indexed yet.`;
  banner.replaceChildren(h("span", {}, label),
    h("button", { class: "primary", on: { click: async () => {
      const path = p.by_user ? s.paths.by_user : s.paths.raw;
      const r = await api("/api/import/path", { method: "POST", body: { path } }); watchJob(r.job_id);
    } } }, "INDEX NOW"));
}

async function refreshAll(reloadRail = true) {
  const tasks = [refreshStats()];
  if (reloadRail) tasks.push(renderRail());
  else tasks.push(renderRail());
  await Promise.all(tasks);
  if (S.tags.length === 0 || S.tab !== "tags") S.tags = await api("/api/tags");
  if (S.tab !== "collections") S.collections = await api("/api/collections");
  renderScope();
  await loadMessages();
}

/* ---------- wiring ---------- */
function debounce(fn, ms) { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; }
function bindFilters() {
  const apply = () => { S.page = 1; S.context = null; loadMessages(); };
  const slow = debounce(apply, 250);
  $("#f-q").addEventListener("input", e => { S.filters.q = e.target.value; slow(); });
  $("#f-from").addEventListener("change", e => { S.filters.date_from = e.target.value; apply(); });
  $("#f-to").addEventListener("change", e => { S.filters.date_to = e.target.value; apply(); });
  $("#f-replies").addEventListener("change", e => { S.filters.replies_only = e.target.checked; apply(); });
  $("#f-files").addEventListener("change", e => { S.filters.attachments_only = e.target.checked; apply(); });
  $("#f-starred").addEventListener("change", e => { S.filters.starred_only = e.target.checked; apply(); });
  $("#f-excluded").addEventListener("change", e => { S.filters.excluded = e.target.value; apply(); });
  $("#f-sort").addEventListener("click", e => { S.sort = S.sort === "asc" ? "desc" : "asc"; e.target.textContent = S.sort === "asc" ? "OLDEST" : "NEWEST"; apply(); });
  $("#rail-search").addEventListener("input", debounce(e => { S.railQuery = e.target.value; renderRail(); }, 250));
  document.querySelectorAll("#tabs button").forEach(b => b.addEventListener("click", () => setActiveTab(b.dataset.tab)));
  $("#btn-exports").addEventListener("click", () => openExports().catch(e => setStatus(e.message)));
  $("#btn-archiver").addEventListener("click", openArchiverInfo);
  $("#btn-import").addEventListener("click", openImport);
  $("#btn-colab").addEventListener("click", () => openColab().catch(e => setStatus(e.message)));
  document.addEventListener("keydown", e => {
    if (e.key === "/" && !/INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName)) { e.preventDefault(); $("#f-q").focus(); }
    if (e.key === "Escape") closeModal();
  });
}

window.addEventListener("DOMContentLoaded", async () => {
  bindFilters();
  try { await refreshAll(); } catch (e) { setStatus("ERROR: " + e.message); }
});
