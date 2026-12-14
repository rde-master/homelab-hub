/* Suche über alles (Strg+K oder „/“): Seiten aus dem Menü, dazu Maschinen, Dienste,
 * Verbindungen und Container aus /search/index.json. Das Verzeichnis wird beim ersten
 * Öffnen geholt, gefiltert wird hier im Browser. */
(function () {
  "use strict";
  var dialog = document.getElementById("cmdk");
  if (!dialog || typeof dialog.showModal !== "function") return;
  var input = document.getElementById("cmdk-q"), list = document.getElementById("cmdk-list");
  var count = document.getElementById("cmdk-count");
  var prefix = dialog.getAttribute("data-prefix") || "";
  var items = null, loading = false, shown = [], active = 0, MAX = 40;

  function pages() {
    var out = [];
    Array.prototype.forEach.call(document.querySelectorAll(".drawer-side .menu a[href]"), function (a) {
      out.push({ t: a.textContent.replace(/\s+\d+\s*$/, "").trim(), s: a.getAttribute("title") || "", h: a.getAttribute("href"), k: "Seite", x: "", abs: true });
    });
    return out;
  }
  function load() {
    if (items || loading) return;
    loading = true;
    fetch(dialog.getAttribute("data-index"), { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then(function (r) { return r.ok ? r.json() : []; })
      .catch(function () { return []; })
      .then(function (data) { items = pages().concat(Array.isArray(data) ? data : []); loading = false; render(); });
  }
  function score(item, words) {
    var title = item.t.toLowerCase(), all = (item.t + " " + item.s + " " + item.k + " " + (item.x || "")).toLowerCase();
    var total = 0;
    for (var i = 0; i < words.length; i++) {
      var w = words[i];
      if (all.indexOf(w) < 0) return -1;
      total += title.indexOf(w) === 0 ? 3 : (title.indexOf(w) >= 0 ? 2 : 1);
    }
    return total + (item.k === "Seite" ? 0.5 : 0);
  }
  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  }
  function render() {
    var words = input.value.toLowerCase().split(/\s+/).filter(Boolean);
    list.textContent = "";
    if (!items) { list.appendChild(el("li", "cmdk-empty", "Wird geladen …")); return; }
    var found = [];
    items.forEach(function (item) {
      var s = words.length ? score(item, words) : (item.k === "Seite" ? 1 : -1);
      if (s >= 0) found.push({ item: item, score: s });
    });
    if (words.length) found.sort(function (a, b) { return b.score - a.score || a.item.t.localeCompare(b.item.t); });
    shown = found.slice(0, MAX).map(function (f) { return f.item; });
    active = Math.min(active, Math.max(0, shown.length - 1));
    if (!shown.length) list.appendChild(el("li", "cmdk-empty", "Nichts gefunden."));
    shown.forEach(function (item, i) {
      var li = el("li", "cmdk-item");
      li.setAttribute("role", "option");
      li.setAttribute("aria-selected", i === active ? "true" : "false");
      var text = el("span", "min-w-0");
      text.appendChild(el("span", "cmdk-item-title block", item.t));
      if (item.s) text.appendChild(el("span", "cmdk-item-sub block", item.s));
      li.appendChild(text);
      li.appendChild(el("span", "cmdk-item-kind", item.k));
      li.addEventListener("click", function () { go(item); });
      li.addEventListener("mousemove", function () { if (active !== i) { active = i; mark(); } });
      list.appendChild(li);
    });
    count.textContent = found.length > MAX ? MAX + " von " + found.length : (words.length ? found.length + " Treffer" : "");
  }
  function mark() {
    Array.prototype.forEach.call(list.children, function (li, i) {
      li.setAttribute("aria-selected", i === active ? "true" : "false");
      if (i === active && li.scrollIntoView) li.scrollIntoView({ block: "nearest" });
    });
  }
  function go(item) {
    if (item) window.location.href = item.abs ? item.h : prefix + item.h;
  }
  function open() {
    if (dialog.open) return;
    input.value = ""; active = 0;
    dialog.showModal();
    load(); render(); input.focus();
  }

  input.addEventListener("input", function () { active = 0; render(); });
  input.addEventListener("keydown", function (e) {
    if (e.key === "ArrowDown") { e.preventDefault(); active = Math.min(shown.length - 1, active + 1); mark(); }
    else if (e.key === "ArrowUp") { e.preventDefault(); active = Math.max(0, active - 1); mark(); }
    else if (e.key === "Enter") { e.preventDefault(); go(shown[active]); }
  });
  dialog.addEventListener("click", function (e) { if (e.target === dialog) dialog.close(); });
  Array.prototype.forEach.call(document.querySelectorAll("[data-search-open]"), function (btn) {
    btn.addEventListener("click", open);
  });
  document.addEventListener("keydown", function (e) {
    var typing = /^(INPUT|TEXTAREA|SELECT)$/.test((e.target.tagName || "")) || e.target.isContentEditable;
    if ((e.ctrlKey || e.metaKey) && !e.altKey && e.key.toLowerCase() === "k") { e.preventDefault(); open(); }
    else if (e.key === "/" && !typing && !e.ctrlKey && !e.metaKey) { e.preventDefault(); open(); }
  });
})();
