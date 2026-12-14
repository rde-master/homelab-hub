// iOS-Widgets: Vorschau und Editor (Seiten /widgets und /widgets/<id>).
//
// Die Vorschau zeichnet genau die Antwort, die auch das Scriptable-Skript von /api/widget
// bekommt (Blöcke, Sperrbildschirm-Inhalt, Farben) — berechnet wird sie nur auf dem Server
// (app/widgets.py). Ändert sich im Formular etwas, holt die Seite sie über /widgets/preview neu.
(function () {
  "use strict";

  var prefix = (document.currentScript && document.currentScript.dataset.prefix) || "";

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  // --- Zeichnen -------------------------------------------------------------------------

  function stamp(iso) {
    var at = new Date(iso);
    return isNaN(at) ? "" : at.toLocaleTimeString("de-DE", { hour: "2-digit", minute: "2-digit" });
  }

  // Wie minimumScaleFactor in Scriptable: zu breiter Text wird kleiner, höchstens bis zur Hälfte.
  function shrink(node, size) {
    if (node.scrollWidth > node.clientWidth && node.clientWidth > 0) {
      node.style.fontSize = Math.max(size * 0.5, size * node.clientWidth / node.scrollWidth) + "px";
    }
  }

  function drawLock(canvas, p) {
    var lock = p.lock;
    if (lock.gauge) {
      var ring = el("div", "widget-lock-ring");
      ring.style.background = "conic-gradient(#fff " + lock.gauge.value * 360 + "deg, rgb(255 255 255 / 0.3) 0)";
      ring.appendChild(el("span", "", lock.gauge.label));
      canvas.appendChild(ring);
    } else if (p.size === "lockInline") {
      canvas.appendChild(el("p", "widget-lock-inline", lock.lines[0] || ""));
    } else {
      var box = el("div", "widget-lock-rect");
      lock.lines.forEach(function (line, i) {
        var row = el("p", "", line);
        if (i === 0 && lock.lines.length > 1) row.style.fontWeight = "600";
        box.appendChild(row);
      });
      canvas.appendChild(box);
    }
  }

  function draw(stage, p) {
    var canvas = stage.querySelector("[data-widget-canvas]");
    var i = stage.dataset.mode === "dark" ? 1 : 0;
    var style = p.style || {};
    var scale = style.scale || 1;
    function color(name) { return (style[name] || style.text)[i]; }

    canvas.textContent = "";
    stage.classList.toggle("widget-stage-lock", !!p.lock);
    if (p.lock) { drawLock(canvas, p); return; }

    var box = el("div", "widget-preview");
    box.dataset.size = p.size;
    box.style.background = style.gradient
      ? "linear-gradient(" + style.gradient[0][i] + ", " + style.gradient[1][i] + ")"
      : style.bg[i];
    canvas.appendChild(box);
    var bigs = [];
    (p.blocks || []).forEach(function (b) {
      var node;
      if (b.type === "title") {
        node = el("p", "widget-title", b.text);
        node.style.color = color("sub");
        node.style.fontSize = 12 * scale + "px";
      } else if (b.type === "big") {
        var size = (p.size === "small" ? 24 : 28) * scale;
        node = el("p", "widget-big", b.value);
        node.style.color = color(b.color);
        node.style.fontSize = size + "px";
        bigs.push([node, size]);
      } else if (b.type === "row") {
        node = el("p", "widget-row");
        node.style.fontSize = 12 * scale + "px";
        var label = el("span", "", b.label);
        label.style.color = color("sub");
        var value = el("span", "", b.value);
        value.style.color = color(b.color || "text");
        node.appendChild(label);
        node.appendChild(value);
      } else if (b.type === "bar") {
        node = el("div", "widget-bar");
        node.style.background = color("track");
        var fill = el("i");
        fill.style.background = color(b.color);
        fill.style.width = Math.max(0, Math.min(1, b.value)) * 100 + "%";
        node.appendChild(fill);
      } else if (b.type === "spacer") {
        node = el("div", "widget-spacer");
      }
      if (node) box.appendChild(node);
    });
    var foot = el("p", "widget-foot", "Stand " + stamp(p.generatedAt));
    foot.style.color = color("sub");
    box.appendChild(foot);
    bigs.forEach(function (pair) { shrink(pair[0], pair[1]); });
  }

  function setMode(stage, mode) {
    stage.dataset.mode = mode;
    Array.prototype.forEach.call(stage.querySelectorAll("[data-widget-mode]"), function (btn) {
      btn.setAttribute("aria-pressed", btn.getAttribute("data-widget-mode") === mode ? "true" : "false");
    });
    if (stage._payload) draw(stage, stage._payload);
  }

  function initStage(stage) {
    try { stage._payload = JSON.parse(stage.getAttribute("data-payload")); } catch (e) { stage._payload = null; }
    var dark = typeof window.domainhubIsDark === "function" && window.domainhubIsDark();
    setMode(stage, dark ? "dark" : "light");
    Array.prototype.forEach.call(stage.querySelectorAll("[data-widget-mode]"), function (btn) {
      btn.addEventListener("click", function () { setMode(stage, btn.getAttribute("data-widget-mode")); });
    });
  }

  // --- Vorschau neu holen ---------------------------------------------------------------

  function refresh(form) {
    var stage = form.querySelector("[data-widget-stage]");
    if (!stage) return;
    var seq = form._seq = (form._seq || 0) + 1;
    fetch(prefix + "/widgets/preview", { method: "POST", body: new FormData(form), credentials: "same-origin" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (p) {
        if (!p || seq !== form._seq) return;   // eine neuere Anfrage ist schon unterwegs
        stage._payload = p;
        draw(stage, p);
      })
      .catch(function () {});
  }

  function changed(form) {
    var count = form.querySelector("[data-widget-area-count]");
    if (count) {
      var n = form.querySelectorAll('input[name="area"]:checked').length;
      count.textContent = n ? n + " gewählt" : "alle";
    }
    var hint = form.querySelector("[data-widget-lock-hint]");
    var size = form.querySelector('input[name="size"]:checked');
    if (hint && size) hint.hidden = size.value.indexOf("lock") !== 0;
    clearTimeout(form._timer);
    form._timer = setTimeout(function () { refresh(form); }, 120);
  }

  // --- Editor: Bausteine und Gestaltung --------------------------------------------------

  function initEditor(form) {
    var hidden = form.querySelector('input[name="layout"]');
    var list = form.querySelector("[data-widget-items]");
    var template = form.querySelector("[data-widget-item-template]");
    var addKind = form.querySelector("[data-widget-add-kind]");
    var addButton = form.querySelector("[data-widget-add]");
    var config = {}, layout = { items: [], style: {} };
    try { config = JSON.parse(form.querySelector("[data-widget-config]").textContent); } catch (e) {}
    try { layout = JSON.parse(hidden.value); } catch (e) {}
    var labels = {};
    (config.kinds || []).forEach(function (k) { labels[k.kind] = k.label; });
    var max = config.max || 12;

    function store() {
      hidden.value = JSON.stringify(layout);
      addButton.disabled = layout.items.length >= max;
    }

    function render() {
      list.textContent = "";
      layout.items.forEach(function (item, i) {
        var row = template.content.firstElementChild.cloneNode(true);
        row.querySelector("[data-label]").textContent = labels[item.kind] || item.kind;
        var title = row.querySelector("[data-title]"), count = row.querySelector("[data-count]");
        if (item.kind === "title") {
          title.hidden = false;
          title.value = item.text || "";
          title.addEventListener("input", function () { item.text = title.value; store(); });
        } else if (item.kind === "issues") {
          count.hidden = false;
          count.value = String(item.count || 3);
          count.addEventListener("change", function () { item.count = Number(count.value); store(); });
        }
        var up = row.querySelector("[data-up]"), down = row.querySelector("[data-down]");
        up.disabled = i === 0;
        down.disabled = i === layout.items.length - 1;
        up.addEventListener("click", function () { move(i, -1); });
        down.addEventListener("click", function () { move(i, 1); });
        row.querySelector("[data-remove]").addEventListener("click", function () {
          layout.items.splice(i, 1);
          update();
        });
        list.appendChild(row);
      });
      if (!layout.items.length) list.appendChild(el("li", "py-2 text-sm text-base-content/50", "Noch kein Baustein — unten einen hinzufügen."));
    }

    function update() { store(); render(); changed(form); }

    function move(i, by) {
      var j = i + by;
      if (j < 0 || j >= layout.items.length) return;
      var item = layout.items.splice(i, 1)[0];
      layout.items.splice(j, 0, item);
      update();
    }

    addButton.addEventListener("click", function () {
      if (layout.items.length >= max) return;
      var kind = addKind.value;
      layout.items.push(kind === "title" ? { kind: kind, text: "" } : kind === "issues" ? { kind: kind, count: 3 } : { kind: kind });
      update();
    });
    Array.prototype.forEach.call(form.querySelectorAll("[data-widget-style]"), function (select) {
      select.addEventListener("change", function () {
        layout.style[select.getAttribute("data-widget-style")] = select.value;
        store();
      });
    });
    store();
    render();
  }

  // --- Skript kopieren ----------------------------------------------------------------------

  document.addEventListener("click", function (e) {
    var btn = e.target.closest ? e.target.closest("[data-widget-copy]") : null;
    if (!btn) return;
    var area = document.querySelector(btn.getAttribute("data-widget-copy"));
    var label = btn.querySelector("[data-widget-copy-label]") || btn;
    if (!area) return;
    function done(ok) {
      label.textContent = ok ? "Kopiert – jetzt in Scriptable einfügen" : "Nicht kopiert – Text markieren und kopieren";
    }
    function fallback() {
      area.focus();
      area.select();
      area.setSelectionRange(0, area.value.length);
      var ok = false;
      try { ok = document.execCommand("copy"); } catch (err) { ok = false; }
      done(ok);
    }
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(area.value).then(function () { done(true); }, fallback);
    } else {
      fallback();
    }
  });

  // --- Start -----------------------------------------------------------------------------

  Array.prototype.forEach.call(document.querySelectorAll("[data-widget-origin]"), function (input) {
    input.value = window.location.origin;   // so erreicht der Browser den Hub — das steht dann im Skript
  });
  Array.prototype.forEach.call(document.querySelectorAll("[data-widget-stage]"), initStage);
  Array.prototype.forEach.call(document.querySelectorAll("[data-widget-form]"), function (form) {
    if (form.hasAttribute("data-widget-editor")) initEditor(form);
    // Eingaben in den Bausteinen (Text der Überschrift, Anzahl) haben ihre eigenen Lauscher,
    // die zuerst laufen; hier kommt danach alles an und löst die neue Vorschau aus.
    form.addEventListener("input", function () { changed(form); });
    form.addEventListener("change", function () { changed(form); });
  });
})();
