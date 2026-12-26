/* Fortschritt der Aktualisieren-Knöpfe.
 *
 * Ein Klick auf ein Formular oder einen Link mit data-progress="Titel" öffnet unten rechts
 * ein Feld, das Schritt für Schritt zeigt, was der Hub gerade tut und worauf er wartet.
 * Die Schritte kommen vom Server (app/progress.py): der Browser denkt sich eine Kennung
 * aus, schickt sie als X-Progress-Id mit und fragt währenddessen /progress/<Kennung> ab.
 *
 *   <form method="post" action="…" data-progress="Updates aktualisieren">   Formular
 *   <a href="…" data-progress="Dockhand neu einlesen">                      Seite neu laden
 *   <button type="submit" name="x" value="1" data-progress="Titel">           nur dieser Knopf
 *   hubProgress.fetch("Reiter laden", url, optionen)                        eigenes fetch()
 *
 * Ohne JavaScript bleiben Formular und Link, was sie sind.
 */
(function () {
  "use strict";
  var PREFIX = ((document.currentScript && document.currentScript.dataset.prefix) || "").replace(/\/$/, "");
  var STORE = "hub-progress-last";
  var POLL_MS = 300;
  var ICONS = {
    done: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6 9 17l-5-5"/></svg>',
    error: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M18 6 6 18"/><path d="m6 6 12 12"/></svg>',
    warn: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M12 8v5"/><path d="M12 17h.01"/></svg>',
    running: '<span class="progress-spin"></span>',
    close: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 6 6 18"/><path d="m6 6 12 12"/></svg>',
    fold: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m6 9 6 6 6-6"/></svg>'
  };

  function esc(text) {
    return String(text == null ? "" : text).replace(/[&<>"]/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c];
    });
  }
  function seconds(ms) {
    if (ms < 950) return Math.max(0, Math.round(ms / 10) * 10) + " ms";
    return (ms / 1000).toFixed(ms < 9950 ? 1 : 0).replace(".", ",") + " s";
  }
  function newId() {
    var bytes = new Uint8Array(12);
    (window.crypto || window.msCrypto).getRandomValues(bytes);
    return "p" + Array.prototype.map.call(bytes, function (b) { return ("0" + b.toString(16)).slice(-2); }).join("");
  }

  // --- das Feld ---------------------------------------------------------------------------
  var panel = null;
  var view = null;       // {title, id, started, snap, finished, timer, hideTimer, sent}

  function build() {
    if (panel) return;
    panel = document.createElement("section");
    panel.className = "progress-panel";
    panel.setAttribute("aria-label", "Fortschritt");
    panel.innerHTML =
      '<header class="progress-head">' +
        '<span class="progress-state" data-p="state"></span>' +
        '<div class="progress-titles"><div class="progress-title" data-p="title"></div>' +
        '<div class="progress-now" data-p="now" role="status" aria-live="polite"></div></div>' +
        '<button type="button" class="progress-btn" data-p="fold" title="Schritte ein- oder ausklappen" aria-expanded="true">' + ICONS.fold + "</button>" +
        '<button type="button" class="progress-btn" data-p="close" title="Schließen">' + ICONS.close + "</button>" +
      "</header>" +
      '<div class="progress-bar" data-p="bar"><i></i></div>' +
      '<ol class="progress-steps" data-p="steps"></ol>' +
      '<footer class="progress-foot" data-p="foot"></footer>';
    document.body.appendChild(panel);
    part("close").addEventListener("click", hide);
    part("fold").addEventListener("click", function () {
      var folded = panel.classList.toggle("is-folded");
      part("fold").setAttribute("aria-expanded", folded ? "false" : "true");
    });
    panel.addEventListener("mouseenter", function () { if (view) clearTimeout(view.hideTimer); });
  }
  function part(name) { return panel.querySelector('[data-p="' + name + '"]'); }

  function hide() {
    if (view) { clearTimeout(view.timer); clearTimeout(view.hideTimer); }
    view = null;
    if (panel) panel.classList.remove("is-open");
    try { sessionStorage.removeItem(STORE); } catch (e) { /* egal */ }
  }

  function open(title, id) {
    build();
    if (view) { clearTimeout(view.timer); clearTimeout(view.hideTimer); }
    view = { title: title, id: id, started: Date.now(), snap: null, finished: false, sent: true };
    panel.classList.remove("is-folded", "is-done", "is-error");
    panel.classList.add("is-open");
    part("fold").setAttribute("aria-expanded", "true");
    render();
    return view;
  }

  function render() {
    if (!view || !panel) return;
    var snap = view.snap || { items: [], total: 0, done: 0, errors: 0, warnings: 0, ms: 0 };
    var drift = view.finished || !view.snapAt ? 0 : Date.now() - view.snapAt;   // seit der letzten Abfrage vergangen
    var items = (snap.items || []).map(function (i) {
      return i.state === "running" && drift ? Object.assign({}, i, { ms: i.ms + drift }) : i;
    });
    var running = items.filter(function (i) { return i.state === "running"; });
    var waiting = running.filter(function (i) { return i.kind === "wait"; }).pop();
    var phase = items.filter(function (i) { return i.kind === "phase"; }).pop();
    var elapsed = view.finished ? (view.totalMs || snap.ms) : Date.now() - view.started;

    var bad = view.finished && (snap.errors > 0 || view.failed);
    var odd = view.finished && !bad && snap.warnings > 0;   // nur Antworten mit Fehlercode, nichts gescheitert
    panel.classList.toggle("is-done", view.finished);
    panel.classList.toggle("is-error", !!bad);
    panel.classList.toggle("is-warn", !!odd);
    part("state").innerHTML = view.finished ? (bad ? ICONS.error : (odd ? ICONS.warn : ICONS.done)) : ICONS.running;
    part("title").textContent = view.title;

    var now;
    if (view.finished) {
      now = view.failed ? view.failed
        : "Fertig nach " + seconds(elapsed)
          + (snap.errors ? " — " + snap.errors + (snap.errors === 1 ? " Schritt gescheitert" : " Schritte gescheitert")
             : (snap.warnings ? " — " + snap.warnings + (snap.warnings === 1 ? " Antwort" : " Antworten") + " mit Fehlercode" : ""));
    } else if (waiting) {
      now = waiting.text + " · seit " + seconds(waiting.ms);
    } else if (phase && phase.state === "running") {
      now = phase.text;
    } else if (!items.length) {
      now = "Anfrage gesendet — wartet auf den Hub · " + seconds(elapsed);
    } else {
      now = "Arbeitet … " + seconds(elapsed);
    }
    part("now").textContent = now;

    var bar = part("bar");
    var known = snap.total > 0;
    bar.classList.toggle("is-unknown", !view.finished && !known);
    bar.firstChild.style.width = view.finished ? "100%" : (known ? Math.max(4, Math.round(100 * snap.done / snap.total)) + "%" : "");

    var list = part("steps");
    var stick = list.scrollHeight - list.scrollTop - list.clientHeight < 40;
    var html = "";
    if (!items.length && !view.finished) {
      html = '<li class="progress-step" data-kind="wait" data-state="running"><span class="progress-ico">' + ICONS.running +
        '</span><span class="progress-text">Anfrage an den Hub gesendet<small>wartet auf die ersten Schritte</small></span></li>';
    }
    items.forEach(function (i) {
      html += '<li class="progress-step" data-kind="' + esc(i.kind) + '" data-state="' + esc(i.state) + '">' +
        '<span class="progress-ico">' + (ICONS[i.state] || "") + "</span>" +
        '<span class="progress-text">' + esc(i.text) + (i.detail ? "<small>" + esc(i.detail) + "</small>" : "") + "</span>" +
        (i.kind === "note" ? "" : '<span class="progress-ms">' + (i.state === "running" ? "seit " : "") + seconds(i.ms) + "</span>") +
        "</li>";
    });
    if (view.finished && !items.length) {
      html = '<li class="progress-step" data-kind="note" data-state="done"><span class="progress-ico">' + ICONS.done +
        '</span><span class="progress-text">Erledigt — der Hub musste dafür keine Gegenstelle abfragen</span></li>';
    }
    list.innerHTML = html;
    var firstError = view.finished && !view.shownError ? list.querySelector('[data-state="error"]') : null;
    if (firstError) {
      view.shownError = true;
      list.scrollTop = Math.max(0, firstError.offsetTop - list.offsetTop - 24);
    } else if (stick && !view.shownError) {
      list.scrollTop = list.scrollHeight;
    }

    var foot = part("foot");
    foot.textContent = items.length
      ? items.length + (items.length === 1 ? " Schritt" : " Schritte") + (known ? " · " + snap.done + " von " + snap.total + " Abschnitten" : "")
        + (view.finished ? "" : " · " + seconds(elapsed))
      : "";
  }

  function poll() {
    if (!view || view.finished) return;
    var mine = view;
    fetch(PREFIX + "/progress/" + mine.id, { credentials: "same-origin", cache: "no-store" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (snap) {
        if (view !== mine) return;
        if (snap && snap.known) { mine.snap = snap; mine.snapAt = Date.now(); }
      })
      .catch(function () { /* nächster Versuch */ })
      .then(function () {
        if (view !== mine || mine.finished || mine.answered) return;
        render();
        mine.timer = setTimeout(poll, POLL_MS);
      });
  }

  function remember() {
    if (!view) return;
    try {
      sessionStorage.setItem(STORE, JSON.stringify({ at: Date.now(), title: view.title, snap: view.snap, ms: view.totalMs, failed: view.failed || "" }));
    } catch (e) { /* egal */ }
  }

  function finish(failed) {
    if (!view) return;
    view.finished = true;
    view.failed = failed || "";
    view.totalMs = Date.now() - view.started;
    clearTimeout(view.timer);
    render();
    var problems = failed || (view.snap && view.snap.errors > 0);
    if (!problems) view.hideTimer = setTimeout(hide, 7000);
  }

  // Wartet, bis auch die Arbeit im Hintergrund fertig ist (Hardware auslesen, Container
  // aktualisieren): die Antwort ist dann schon da, der Vorgang aber noch nicht zu Ende.
  function settled(mine) {
    return new Promise(function (resolve) {
      function check() {
        fetch(PREFIX + "/progress/" + mine.id, { credentials: "same-origin", cache: "no-store" })
          .then(function (r) { return r.ok ? r.json() : null; })
          .catch(function () { return null; })
          .then(function (snap) {
            if (view !== mine) return resolve();
            if (snap && snap.known) { mine.snap = snap; mine.snapAt = Date.now(); }
            render();
            if (!snap || !snap.known || snap.finished) return resolve();
            setTimeout(check, POLL_MS);
          });
      }
      check();
    });
  }

  /* Führt `start(kopfzeilen)` aus (liefert ein Promise, meist von fetch) und zeigt dabei
   * den Fortschritt. Das zurückgegebene Promise liefert, was `start` liefert. */
  function run(title, start) {
    var id = newId();
    var mine = open(title, id);
    mine.timer = setTimeout(poll, 120);
    var ticker = setInterval(function () { if (view === mine && !mine.finished) render(); else clearInterval(ticker); }, 100);
    var headers = { "X-Progress-Id": id };
    return Promise.resolve().then(function () { return start(headers, id); }).then(function (value) {
      mine.answered = true;   // ab hier fragt settled() weiter, bis auch der Hintergrund fertig ist
      clearTimeout(mine.timer);
      return settled(mine).then(function () { return value; });
    }, function (error) {
      if (view === mine) finish("Abgebrochen: " + (error && error.message ? error.message : "keine Verbindung zum Hub"));
      throw error;
    });
  }

  function go(url) {
    var target = new URL(url, location.href);
    if (target.pathname === location.pathname && target.search === location.search) {
      if (target.hash && target.hash !== location.hash) history.replaceState(null, "", target.href);
      location.reload();
    } else {
      location.assign(target.href);
    }
  }

  function busy(button, on) {
    if (!button) return;
    button.classList.toggle("is-busy", on);
    if (on) button.setAttribute("aria-busy", "true"); else button.removeAttribute("aria-busy");
    button.disabled = on;
  }

  // --- Formulare: absenden, Schritte zeigen, dann zum Ziel der Weiterleitung -------------
  document.addEventListener("submit", function (event) {
    var form = event.target;
    // data-progress am Formular — oder nur an dem Knopf, mit dem abgeschickt wurde (z.B. „Speichern & abgleichen“)
    var viaButton = event.submitter && event.submitter.hasAttribute && event.submitter.hasAttribute("data-progress");
    if (!form.matches || !(form.matches("form[data-progress]") || viaButton) || event.defaultPrevented) return;
    if ((form.method || "get").toLowerCase() !== "post" || !window.fetch || !window.URLSearchParams) return;
    event.preventDefault();
    var button = event.submitter || form.querySelector('button[type="submit"], button:not([type])');
    var data = new FormData(form);
    if (event.submitter && event.submitter.name) data.append(event.submitter.name, event.submitter.value);
    var multipart = (form.enctype || "").indexOf("multipart") === 0;
    busy(button, true);
    var title = (viaButton && event.submitter.dataset.progress) || form.dataset.progress;
    var action = (viaButton && event.submitter.formAction) || form.action;
    run(title || (button ? button.textContent.trim() : "Aktualisieren"), function (headers) {
      return fetch(action, { method: "POST", body: multipart ? data : new URLSearchParams(data), headers: headers,
                                  credentials: "same-origin" });
    }).then(function (response) {
      var target = response.headers.get("X-Progress-Location");
      if (view) { view.finished = true; view.totalMs = Date.now() - view.started; }
      remember();
      if (target) return go(target);
      // keine Weiterleitung: die Antwort ist selbst die Seite (z.B. eine Fehlermeldung)
      return response.text().then(function (html) {
        document.open(); document.write(html); document.close();
      });
    }).catch(function () { busy(button, false); });
  });

  // --- Links, die eine Seite neu einlesen ---------------------------------------------------
  document.addEventListener("click", function (event) {
    var link = event.target.closest ? event.target.closest("a[data-progress]") : null;
    if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || !window.fetch) return;
    event.preventDefault();
    link.classList.add("is-busy");
    link.setAttribute("aria-busy", "true");
    var url = new URL(link.href, location.href);
    var pid = "";
    run(link.dataset.progress || link.textContent.trim(), function (headers, id) {
      pid = id;
      headers["X-Progress-Capture"] = "1";
      return fetch(url.href, { headers: headers, credentials: "same-origin" });
    }).then(function () {
      if (view) { view.finished = true; view.totalMs = Date.now() - view.started; }
      remember();
      // die fertige Seite liegt beim Hub bereit — abholen statt alles noch einmal abzufragen
      url.searchParams.set("_progress_result", pid);
      location.assign(url.href);
    }).catch(function () {
      link.classList.remove("is-busy");
      link.removeAttribute("aria-busy");
    });
  });

  // --- nach dem Neuladen: zeigen, was eben passiert ist ---------------------------------------
  function restore() {
    // die Abhol-Kennung gehört nicht in die Adresszeile
    if (location.search.indexOf("_progress_result=") !== -1) {
      var clean = new URL(location.href);
      clean.searchParams.delete("_progress_result");
      history.replaceState(null, "", clean.pathname + clean.search + clean.hash);
    }
    var raw = null;
    try { raw = sessionStorage.getItem(STORE); sessionStorage.removeItem(STORE); } catch (e) { /* egal */ }
    if (!raw) return;
    var last;
    try { last = JSON.parse(raw); } catch (e) { return; }
    if (!last || Date.now() - last.at > 20000) return;
    build();
    view = { title: last.title, id: "", started: Date.now() - (last.ms || 0), snap: last.snap, finished: true,
             totalMs: last.ms || (last.snap ? last.snap.ms : 0), failed: last.failed };
    panel.classList.add("is-open");
    var problems = last.failed || (last.snap && last.snap.errors > 0);
    if (!problems) {
      panel.classList.add("is-folded");
      part("fold").setAttribute("aria-expanded", "false");
      view.hideTimer = setTimeout(hide, 7000);
    }
    render();
  }

  window.hubProgress = {
    run: run,
    /* fetch() mit Fortschritt: für Stellen, die selbst nachladen (Reiter, Pi-hole-Stand). */
    fetch: function (title, url, options) {
      var mine;
      return run(title, function (headers) {
        mine = view;
        options = options || {};
        var merged = {};
        Object.keys(options.headers || {}).forEach(function (k) { merged[k] = options.headers[k]; });
        Object.keys(headers).forEach(function (k) { merged[k] = headers[k]; });
        return fetch(url, Object.assign({}, options, { headers: merged }));
      }).then(function (response) {
        if (view === mine) finish(response.ok || response.status === 404 ? "" : "Der Hub antwortet mit HTTP " + response.status);
        return response;
      });
    }
  };

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", restore); else restore();
})();
