/* Reiter der Bearbeiten-Maske eines Eintrags.
 * Formular-Reiter (Allgemein, Proxy, DNS, Docker & Proxmox) gehören zu
 * einem gemeinsamen Formular mit einem Speichern-Knopf; die Reiter der
 * Integrationen werden erst beim ersten Öffnen vom Server geholt, weil sie
 * externe Systeme abfragen. Der aktive Reiter steht im URL-Fragment
 * (#dashy …), damit Aktionen und Speichern auf denselben Reiter zurückführen.
 */
(function () {
  var bar = document.getElementById("entry-tabs");
  if (!bar) return;
  var form = document.getElementById("entry-form");
  var buttons = Array.prototype.slice.call(bar.querySelectorAll("[data-tab]"));
  var panels = Array.prototype.slice.call(document.querySelectorAll("[data-tab-panel]"));
  var loading = document.getElementById("entry-tab-loading");
  var tabField = form ? form.querySelector('input[name="entry_tab"]') : null;
  var loaded = {};

  function panelFor(id) {
    return panels.filter(function (p) { return p.dataset.tabPanel === id; })[0];
  }

  // `title`: beim ausdrücklichen „Neu laden“ zeigt das Fortschrittsfeld (progress.js),
  // welche Gegenstelle gerade gefragt wird.
  function load(panel, id, title) {
    loaded[id] = true;
    panel.innerHTML = loading ? loading.innerHTML : "";
    var request = title && window.hubProgress
      ? window.hubProgress.fetch(title, panel.dataset.src, { credentials: "same-origin" })
      : fetch(panel.dataset.src, { credentials: "same-origin" });
    request
      .then(function (response) {
        return response.text().then(function (html) {
          if (!response.ok && response.status !== 404) throw new Error("HTTP " + response.status);
          return html;
        });
      })
      .then(function (html) {
        panel.innerHTML = html;
        // Läuft im Reiter noch etwas (z.B. Hardware per SSH), gleich nachsehen.
        var wait = panel.querySelector("[data-tab-autoreload]");
        if (wait) setTimeout(function () {
          if (!panel.classList.contains("hidden")) load(panel, id); else loaded[id] = false;
        }, Number(wait.dataset.tabAutoreload) || 4000);
      })
      .catch(function (error) {
        loaded[id] = false;
        panel.innerHTML = '<div role="alert" class="alert alert-error alert-soft text-sm">Konnte nicht geladen werden (' +
          String(error.message).replace(/[<>&]/g, "") + ') <button type="button" class="btn btn-xs" data-tab-reload>Erneut versuchen</button></div>';
      });
  }

  function show(id, remember) {
    var button = buttons.filter(function (b) { return b.dataset.tab === id; })[0] || buttons[0];
    id = button.dataset.tab;
    buttons.forEach(function (b) {
      var active = b === button;
      b.classList.toggle("tab-active", active);
      b.setAttribute("aria-selected", active ? "true" : "false");
    });
    panels.forEach(function (p) { p.classList.toggle("hidden", p.dataset.tabPanel !== id); });
    if (form) form.classList.toggle("hidden", button.dataset.kind !== "form");
    if (tabField) tabField.value = button.dataset.kind === "form" ? id : "";
    var panel = panelFor(id);
    if (panel && panel.dataset.src && !loaded[id]) load(panel, id);
    if (remember && location.hash !== "#" + id) history.replaceState(null, "", "#" + id);
  }

  buttons.forEach(function (b) {
    b.addEventListener("click", function () { show(b.dataset.tab, true); });
  });

  // „Neu laden“ in einem nachgeladenen Reiter.
  document.addEventListener("click", function (event) {
    var trigger = event.target.closest("[data-tab-reload]");
    if (!trigger) return;
    var panel = trigger.closest("[data-tab-panel]");
    if (!panel || !panel.dataset.src) return;
    var button = buttons.filter(function (b) { return b.dataset.tab === panel.dataset.tabPanel; })[0];
    var name = button ? button.textContent.trim().replace(/\s+/g, " ") : "Reiter";
    load(panel, panel.dataset.tabPanel, "„" + name + "“ neu laden");
  });

  // Pflichtfeld auf einem anderen Reiter leer: dorthin wechseln, sonst
  // blockiert der Browser das Absenden ohne sichtbaren Hinweis.
  if (form) form.addEventListener("invalid", function (event) {
    var panel = event.target.closest("[data-tab-panel]");
    if (panel && panel.classList.contains("hidden")) show(panel.dataset.tabPanel, true);
  }, true);

  // Verknüpfungs-Punkte: externe Integrationen nach dem Laden abfragen.
  function setLinks(links) {
    buttons.forEach(function (b) {
      var dot = b.querySelector("[data-link-dot]");
      var link = links[b.dataset.tab];
      if (!dot || !link) return;
      dot.dataset.state = link.state;
      dot.setAttribute("aria-label", link.title);
      b.title = b.textContent.trim() + ": " + link.title;
    });
  }
  if (bar.dataset.linksSrc && bar.querySelector('[data-link-dot][data-state="loading"], [data-tab="sync"] [data-link-dot]')) {
    fetch(bar.dataset.linksSrc, { credentials: "same-origin" })
      .then(function (response) { if (!response.ok) throw new Error("HTTP " + response.status); return response.json(); })
      .then(setLinks)
      .catch(function () {
        Array.prototype.slice.call(bar.querySelectorAll('[data-link-dot][data-state="loading"]')).forEach(function (dot) {
          dot.dataset.state = "error";
          dot.setAttribute("aria-label", "Stand nicht abrufbar");
        });
      });
  }

  window.addEventListener("hashchange", function () { show(location.hash.slice(1), false); });
  show(location.hash.slice(1), false);
})();
