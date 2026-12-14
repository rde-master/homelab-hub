/* Netzwerk-Topologie als Kacheln, von links nach rechts:
 *   Proxmox-Node  →  Maschine  →  Dienst
 * Jede Kachel zeigt Adresse, Update-Stand und Uptime-Kuma-Status und trägt
 * die Aktionen (Bearbeiten, Ansible, Öffnen). Die Anordnung übernimmt das
 * Browser-Layout (verschachtelte Flex-Container, feste Spaltenbreiten); das
 * Skript baut nur die Kacheln, zeichnet die rechtwinkligen Verbindungen
 * nach und stellt Verschieben (Ziehen) und Zoomen (Scrollen) bereit.
 * Kein Framework, keine externe Bibliothek.
 */
(function () {
  var viewport = document.getElementById("topology-viewport");
  if (!viewport) return;
  var world = document.getElementById("topology-world");
  var svgNS = "http://www.w3.org/2000/svg";
  var edgeLayer = document.createElementNS(svgNS, "svg");
  edgeLayer.setAttribute("class", "topo-edges");
  var tree = document.createElement("div");
  tree.className = "topo-forest";
  world.appendChild(edgeLayer);
  world.appendChild(tree);

  var isNetworkView = viewport.dataset.view === "network";
  if (isNetworkView) world.classList.add("topo-wide");
  var apiUrl = viewport.dataset.apiUrl;
  var entryUrlBase = viewport.dataset.entryUrlBase;
  var ansibleUrlBase = viewport.dataset.ansibleUrlBase;
  var kumaEnabled = viewport.dataset.kuma === "1";

  // Spaltenbreiten wie im CSS (--topo-w0..2, --topo-gap).
  var COLUMN = { network: 0, proxmox: 0, host: 1, unmanaged: 1, service: 2 };
  var COL_WIDTH = [220, 300, 300];
  var COL_GAP = 72;

  var state = { x: 24, y: 24, k: 1 };

  // Ausrichtung: "vertical" = von links nach rechts (Geschwister untereinander),
  // "horizontal" = von oben nach unten (Geschwister nebeneinander).
  var orientation = "vertical";
  try { if (localStorage.getItem("topo-orientation") === "horizontal") orientation = "horizontal"; } catch (e) { /* ohne Speicher */ }
  var lastData = null;

  function esc(text) {
    return String(text == null ? "" : text).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  function icon(name) {
    var tpl = document.getElementById("ico-" + name);
    return tpl ? tpl.innerHTML : "";
  }

  function showError(text) {
    viewport.innerHTML = '<div class="p-6 text-sm text-error">' + esc(text) + "</div>";
  }

  // --- Kacheln ---------------------------------------------------------

  function chip(variant, text, title, href) {
    var inner = '<span class="topo-chip topo-chip-' + variant + '"' + (title ? ' title="' + esc(title) + '"' : "") + ">" +
      '<span class="topo-chip-dot"></span>' + esc(text) + "</span>";
    return href ? '<a href="' + esc(href) + '" target="_blank" rel="noopener" class="topo-chip-link">' + inner + "</a>" : inner;
  }

  function action(href, iconName, label, extra) {
    return '<a href="' + esc(href) + '" class="topo-action"' + (extra || "") + ">" + icon(iconName) + esc(label) + "</a>";
  }

  function updateChip(n) {
    if (n.kind === "host") {
      var known = n.updateCount != null || n.containerUpdates != null, out = "";
      if (!known) return "";
      if (n.updateCount > 0) out += chip("warning", n.updateCount + " Paket" + (n.updateCount === 1 ? "" : "e"), "Ausstehende Paket-Updates laut Update-Dashboard");
      if (n.containerUpdates > 0) out += chip("warning", n.containerUpdates + " Container", "Neues Image laut Dockhand: " + (n.containerNames || []).join(", "));
      return out || chip("success", "aktuell", "Keine ausstehenden Updates");
    }
    if (n.kind === "service" && n.updateKnown) {
      return n.hasUpdate ? chip("warning", "Update verfügbar", "Neues Image laut Dockhand") : chip("success", "aktuell", "Kein Image-Update offen");
    }
    return "";
  }

  function kumaChip(n) {
    if (!kumaEnabled || (n.kind !== "host" && n.kind !== "service")) return "";
    if (!n.kuma) return chip("neutral", "kein Monitor", "Mit keinem Uptime-Kuma-Monitor verknüpft");
    var html = chip(n.kuma.variant, "Kuma: " + n.kuma.label, n.kuma.detail || "", n.kuma.url);
    if (n.kuma.certWarning) html += chip("warning", "Zert. " + n.kuma.certDays + " T", "TLS-Zertifikat läuft bald ab");
    return html;
  }

  function uplinkChip(n) {
    var up = n.uplink;
    if (!up) return "";
    if (!up.wired) return chip("info", "WLAN · " + up.device, "Verbunden über den Access Point " + up.device);
    var text = (up.port ? "Port " + up.port + " · " : "") + up.device;
    var title = "Steckt an " + up.device + (up.port ? ", Port " + up.port : "") +
      (up.via ? " (über " + up.via + ", das den Port mit seinen VMs/Containern teilt)" : "");
    return chip("info", text, title);
  }

  // Farbe der Verbindung nach verhandelter Geschwindigkeit (Mbit/s).
  var SPEED_STEPS = [
    { min: 25000, color: "#ec4899", label: "25 Gbit/s" },
    { min: 10000, color: "#a855f7", label: "10 Gbit/s" },
    { min: 5000, color: "#3b82f6", label: "5 Gbit/s" },
    { min: 2500, color: "#06b6d4", label: "2,5 Gbit/s" },
    { min: 1000, color: "#22c55e", label: "1 Gbit/s" },
    { min: 100, color: "#f59e0b", label: "100 Mbit/s" },
    { min: 1, color: "#ef4444", label: "10 Mbit/s" },
  ];
  function speedStep(speed) {
    if (!speed) return null;
    for (var i = 0; i < SPEED_STEPS.length; i++) if (speed >= SPEED_STEPS[i].min) return SPEED_STEPS[i];
    return null;
  }

  // Anordnung wie am Gerät: Switches mit bis zu 8 Ports einreihig, größere
  // zweireihig mit 1 über 2, 3 über 4 usw.
  function portLayout(n) {
    var count = n.ports ? n.ports.length : 0;
    var rows = count <= 8 ? 1 : 2;
    var cols = Math.ceil(count / rows);
    var size = cols > 12 ? 16 : 19;
    return { rows: rows, cols: cols, size: size, width: Math.max(300, cols * (size + 3) + 34) };
  }

  function portStrip(n) {
    if (!n.ports || !n.ports.length) return "";
    var layout = portLayout(n);
    var sorted = n.ports.slice().sort(function (a, b) { return a.idx - b.idx; });
    return '<div class="topo-ports" style="--port-size:' + layout.size + "px;--port-rows:" + layout.rows + '">' + sorted.map(function (p) {
      var step = p.up ? speedStep(p.speed) : null;
      var cls = "topo-port" + (p.up ? " is-up" : "") + (p.uplink ? " is-uplink" : "") + (p.devices.length ? " has-device" : "");
      var title = "Port " + p.idx + (p.up ? " · " + p.speed + " Mbit/s" : " · nicht verbunden") +
        (p.poe ? " · PoE " + p.poe.toFixed(1) + " W" : "") + (p.uplink ? " · Uplink" : "") +
        (p.devices.length ? " · " + p.devices.join(", ") : "");
      return '<span class="' + cls + '" data-idx="' + p.idx + '" title="' + esc(title) + '"' +
        (step ? ' style="--port-color:' + step.color + '"' : "") + ">" + p.idx + "</span>";
    }).join("") + "</div>";
  }

  function networkCardHtml(n) {
    var iconName = { "Router": "waypoints", "Switch": "network", "Access Point": "wifi" }[n.deviceType] || "server";
    var chips = chip(n.online ? "success" : "error", n.online ? "online" : "offline");
    if (n.portsTotal) chips += chip("neutral", n.portsUsed + "/" + n.portsTotal + " Ports belegt");
    return '<article class="topo-card topo-kind-network" data-id="' + esc(n.id) + '" style="width:' + portLayout(n).width + 'px" title="' + esc(n.title || "") + '">' +
      '<div class="topo-head"><span class="topo-ico">' + icon(iconName) + '</span><span class="topo-name" title="' + esc(n.label) + '">' + esc(n.label) + "</span></div>" +
      '<div class="topo-badges"><span class="topo-badge">' + esc(n.deviceType) + "</span></div>" +
      '<div class="topo-meta">' + esc((n.address || "") + (n.model ? " · " + n.model : "")) + "</div>" +
      '<div class="topo-chips">' + chips + "</div>" +
      (n.version ? '<div class="topo-detail">Firmware ' + esc(n.version) + "</div>" : "") +
      portStrip(n) +
      (n.url ? '<div class="topo-actions">' + action(n.url, "external-link", "In UniFi öffnen", ' target="_blank" rel="noopener"') + "</div>" : "") +
      "</article>";
  }

  function cardHtml(n) {
    if (n.kind === "network") return networkCardHtml(n);
    var cls = "topo-card topo-kind-" + n.kind;
    if (n.group === "disabled") cls += " topo-disabled";
    if (n.external) cls += " topo-external";
    var iconName = { proxmox: "network", host: "server", service: "globe", unmanaged: "server" }[n.kind] || "server";
    var badges = "";
    if (n.external) badges += '<span class="topo-badge topo-badge-external">extern</span>';
    if (n.group === "disabled") badges += '<span class="topo-badge">deaktiviert</span>';
    if (n.kind === "unmanaged") badges += '<span class="topo-badge">nicht verwaltet</span>';

    var name = n.entry_id
      ? '<a href="' + esc(entryUrlBase + n.entry_id) + '" class="topo-name" title="' + esc(n.label) + '">' + esc(n.label) + "</a>"
      : '<span class="topo-name" title="' + esc(n.label) + '">' + esc(n.label) + "</span>";

    var meta = "";
    if (n.kind === "host") {
      meta = esc(n.address || "") + (n.docker ? " · Docker" : "");
    } else if (n.kind === "service") {
      meta = esc((n.scheme || "") + "://" + (n.address || "") + (n.port ? ":" + n.port : ""));
    } else if (n.kind === "unmanaged") {
      meta = "kein eigener Host-Eintrag";
    } else if (n.kind === "proxmox") {
      meta = esc(n.source || "Proxmox");
    }

    var chips = "";
    if (n.kind === "proxmox") {
      var machines = n.children.length;
      chips += chip("neutral", machines + " Maschine" + (machines === 1 ? "" : "n"));
      var updates = n.children.reduce(function (sum, c) { return sum + (c.updateCount || 0) + (c.containerUpdates || 0); }, 0);
      if (updates) chips += chip("warning", updates + " Updates gesamt", "Summe über alle Maschinen dieses Nodes");
      var down = n.children.filter(function (c) { return c.kuma && c.kuma.variant === "error"; }).length;
      if (down) chips += chip("error", down + " offline", "Maschinen, die Uptime Kuma als offline meldet");
      chips += uplinkChip(n);
    } else {
      chips = uplinkChip(n) + updateChip(n) + kumaChip(n);
    }

    var actions = "";
    if (n.entry_id) {
      actions += action(entryUrlBase + n.entry_id, "pencil", "Bearbeiten");
      if (n.kind === "host") actions += action(ansibleUrlBase + n.entry_id, "play", "Ansible");
      if (n.kind === "service" && n.openUrl) actions += action(n.openUrl, "external-link", "Öffnen", ' target="_blank" rel="noopener"');
    }

    return '<article class="' + cls + '" data-id="' + esc(n.id) + '">' +
      '<div class="topo-head"><span class="topo-ico">' + icon(iconName) + "</span>" + name + "</div>" +
      (badges ? '<div class="topo-badges">' + badges + "</div>" : "") +
      '<div class="topo-meta">' + meta + "</div>" +
      (n.note ? '<div class="topo-note">' + esc(n.note) + "</div>" : "") +
      (chips ? '<div class="topo-chips">' + chips + "</div>" : "") +
      (n.kuma && n.kuma.detail ? '<div class="topo-detail">' + esc(n.kuma.detail) + "</div>" : "") +
      (actions ? '<div class="topo-actions">' + actions + "</div>" : "") +
      "</article>";
  }

  function offsetFor(col) {
    var x = 0;
    for (var i = 0; i < col; i++) x += COL_WIDTH[i] + COL_GAP;
    return x;
  }

  function treeHtml(n) {
    var children = n.children.length
      ? '<div class="topo-children">' + n.children.map(treeHtml).join("") + "</div>"
      : "";
    return '<div class="topo-tree">' + cardHtml(n) + children + "</div>";
  }

  // --- Verbindungen ------------------------------------------------------

  function relativeRect(el) {
    var r = el.getBoundingClientRect();
    var w = world.getBoundingClientRect();
    return { l: (r.left - w.left) / state.k, r: (r.right - w.left) / state.k,
             t: (r.top - w.top) / state.k, b: (r.bottom - w.top) / state.k,
             x: ((r.left + r.right) / 2 - w.left) / state.k,
             y: ((r.top + r.bottom) / 2 - w.top) / state.k };
  }

  function edgeLabel(e) {
    if (e.wireless && !e.parentPort) return { text: "WLAN", title: "Drahtlos verbunden" };
    if (!e.parentPort) return null;
    var step = speedStep(e.speed);
    var text = "Port " + e.parentPort + (e.childPort ? " ⇄ " + e.childPort : "");
    var title = "Port " + e.parentPort + " am übergeordneten Gerät" + (e.childPort ? ", Port " + e.childPort + " am angeschlossenen Gerät" : "") +
      (step ? " · " + step.label : "") + (e.via ? " (über " + e.via + ")" : "");
    return { text: text, title: title, color: step && step.color };
  }

  // Senkrechte Mitte eines Port-Kästchens in Welt-Koordinaten (Zeile des Ports).
  function portY(card, idx) {
    if (!card || !idx) return null;
    var box = card.querySelector('.topo-port[data-idx="' + idx + '"]');
    if (!box) return null;
    var r = box.getBoundingClientRect(), w = world.getBoundingClientRect();
    return ((r.top + r.bottom) / 2 - w.top) / state.k;
  }

  // Waagrechte Mitte eines Port-Kästchens in Welt-Koordinaten (horizontale Ausrichtung).
  function portX(card, idx) {
    if (!card || !idx) return null;
    var box = card.querySelector('.topo-port[data-idx="' + idx + '"]');
    if (!box) return null;
    var r = box.getBoundingClientRect(), w = world.getBoundingClientRect();
    return ((r.left + r.right) / 2 - w.left) / state.k;
  }

  function drawEdges(edges) {
    var paths = [];
    Array.prototype.slice.call(world.querySelectorAll(".topo-edge-label")).forEach(function (el) { el.remove(); });
    edges.forEach(function (e) {
      var child = world.querySelector('[data-id="' + e.from + '"]');
      var parent = world.querySelector('[data-id="' + e.to + '"]');
      if (!child || !parent) return;
      var p = relativeRect(parent), c = relativeRect(child);
      if (orientation === "horizontal") {
        // Von der Unterkante des Elternteils (am Port) zur Oberkante des Kindes.
        var px = portX(parent, e.parentPort), cx = portX(child, e.childPort);
        var x1 = px === null ? p.x : px, x2 = cx === null ? c.x : cx;
        var midY = p.b + (c.t - p.b) / 2;
        var hStep = speedStep(e.speed);
        paths.push({ d: "M" + x1 + " " + p.b + "V" + midY + "H" + x2 + "V" + c.t, color: hStep && hStep.color, wireless: e.wireless });
        var hLabel = edgeLabel(e);
        if (hLabel) {
          var hPill = document.createElement("span");
          hPill.className = "topo-edge-label";
          hPill.textContent = hLabel.text;
          hPill.title = hLabel.title;
          if (hLabel.color) hPill.style.borderColor = hLabel.color;
          hPill.style.left = x2 + "px";
          hPill.style.top = (midY + (c.t - midY) / 2) + "px";
          world.appendChild(hPill);
        }
        return;
      }
      // Die Linie tritt auf Höhe des Ports aus der Kachel aus (und bei einem
      // Gerät als Kind auf Höhe von dessen Uplink-Port wieder ein).
      var py = portY(parent, e.parentPort);
      var cy = portY(child, e.childPort);
      var y1 = py === null ? p.y : py, y2 = cy === null ? c.y : cy;
      var mid = p.r + (c.l - p.r) / 2;
      var step = speedStep(e.speed);
      paths.push({ d: "M" + p.r + " " + y1 + "H" + mid + "V" + y2 + "H" + c.l, color: step && step.color, wireless: e.wireless });
      c = { l: c.l, r: c.r, y: y2 };
      var label = edgeLabel(e);
      if (label) {
        var pill = document.createElement("span");
        pill.className = "topo-edge-label";
        pill.textContent = label.text;
        pill.title = label.title;
        if (label.color) pill.style.borderColor = label.color;
        pill.style.left = (mid + (c.l - mid) / 2) + "px";
        pill.style.top = c.y + "px";
        world.appendChild(pill);
      }
    });
    while (edgeLayer.firstChild) edgeLayer.removeChild(edgeLayer.firstChild);
    paths.forEach(function (item) {
      var path = document.createElementNS(svgNS, "path");
      path.setAttribute("d", item.d);
      path.setAttribute("class", "topo-edge" + (item.color ? " is-speed" : "") + (item.wireless ? " is-wireless" : ""));
      if (item.color) path.setAttribute("style", "stroke:" + item.color);
      edgeLayer.appendChild(path);
    });
    edgeLayer.setAttribute("width", world.offsetWidth);
    edgeLayer.setAttribute("height", world.offsetHeight);
  }

  // --- Ansicht: Verschieben und Zoomen -------------------------------------

  function apply() {
    world.style.transform = "translate(" + state.x + "px," + state.y + "px) scale(" + state.k + ")";
  }

  function fit() {
    var availW = viewport.clientWidth - 48;
    var availH = viewport.clientHeight - 48;
    var k = Math.min(1, availW / world.offsetWidth, availH / world.offsetHeight);
    state.k = Math.max(0.4, k);
    state.x = 24;
    state.y = 24;
    apply();
  }

  viewport.addEventListener("wheel", function (event) {
    event.preventDefault();
    var rect = viewport.getBoundingClientRect();
    var px = event.clientX - rect.left, py = event.clientY - rect.top;
    var factor = Math.exp(-event.deltaY * 0.0015);
    var k = Math.min(1.6, Math.max(0.3, state.k * factor));
    state.x = px - (px - state.x) * (k / state.k);
    state.y = py - (py - state.y) * (k / state.k);
    state.k = k;
    apply();
  }, { passive: false });

  var drag = null;
  viewport.addEventListener("pointerdown", function (event) {
    if (event.button !== 0 || event.target.closest("a, button")) return;
    drag = { x: event.clientX, y: event.clientY, sx: state.x, sy: state.y };
    viewport.setPointerCapture(event.pointerId);
    viewport.classList.add("is-panning");
  });
  viewport.addEventListener("pointermove", function (event) {
    if (!drag) return;
    state.x = drag.sx + event.clientX - drag.x;
    state.y = drag.sy + event.clientY - drag.y;
    apply();
  });
  function endDrag() { drag = null; viewport.classList.remove("is-panning"); }
  viewport.addEventListener("pointerup", endDrag);
  viewport.addEventListener("pointercancel", endDrag);

  var orientButton = document.getElementById("topo-orient");
  function updateOrientButton() {
    if (!orientButton) return;
    var horizontal = orientation === "horizontal";
    orientButton.setAttribute("aria-pressed", horizontal ? "true" : "false");
    orientButton.querySelector(".topo-orient-label").textContent = horizontal ? "Horizontal" : "Vertikal";
  }
  if (orientButton) {
    updateOrientButton();
    orientButton.addEventListener("click", function () {
      orientation = orientation === "horizontal" ? "vertical" : "horizontal";
      try { localStorage.setItem("topo-orientation", orientation); } catch (e) { /* ohne Speicher */ }
      updateOrientButton();
      if (lastData) render(lastData);
    });
  }

  var fitButton = document.getElementById("topo-fit");
  if (fitButton) fitButton.addEventListener("click", fit);

  // --- Start -----------------------------------------------------------------

  // --- Legende als Filter -------------------------------------------------
  // Innerhalb einer Gruppe (Art / Eigenschaft / Status) gilt „oder“, zwischen
  // Gruppen „und“. Nicht passende Kacheln werden abgeblendet, Vorfahren
  // passender Kacheln nur halb, damit der Weg dorthin sichtbar bleibt.

  var allNodes = [];
  var legendReady = false;
  var selected = { kind: {}, prop: {}, status: {} };

  function matches(n, group, key) {
    if (group === "kind") return n.kind === key;
    if (group === "prop") return key === "external" ? !!n.external : n.group === "disabled";
    if (key === "updates") return !!n._updates;
    if (key === "kuma-up") return !!n._kumaUp;
    return !!n._kumaDown;
  }

  function nodeVisible(n) {
    return Object.keys(selected).every(function (group) {
      var keys = Object.keys(selected[group]);
      return !keys.length || keys.some(function (key) { return matches(n, group, key); });
    });
  }

  function applyFilter() {
    var active = Object.keys(selected).some(function (g) { return Object.keys(selected[g]).length; });
    var match = {};
    allNodes.forEach(function (n) { match[n.id] = !active || nodeVisible(n); });
    var context = {};
    if (active) {
      allNodes.forEach(function (n) {
        if (!match[n.id]) return;
        for (var p = n.parent; p; p = p.parent) context[p.id] = true;
      });
    }
    allNodes.forEach(function (n) {
      var el = world.querySelector('[data-id="' + n.id + '"]');
      if (!el) return;
      el.classList.toggle("is-dim", active && !match[n.id] && !context[n.id]);
      el.classList.toggle("is-context", active && !match[n.id] && !!context[n.id]);
      el.classList.toggle("is-match", active && match[n.id]);
    });
    var reset = document.getElementById("topo-filter-reset");
    if (reset) reset.classList.toggle("hidden", !active);
  }

  function initLegend() {
    allNodes.forEach(function (n) {
      var kids = n.children || [];
      n._updates = n.kind === "proxmox" ? kids.some(function (c) { return c.updateCount > 0 || c.containerUpdates > 0; })
        : (n.updateCount > 0 || n.containerUpdates > 0 || (n.kind === "service" && n.updateKnown && n.hasUpdate));
      var variants = n.kind === "proxmox" ? kids.map(function (c) { return c.kuma && c.kuma.variant; }) : [n.kuma && n.kuma.variant];
      n._kumaUp = variants.indexOf("success") >= 0;
      n._kumaDown = variants.indexOf("error") >= 0;
    });
    Array.prototype.slice.call(document.querySelectorAll(".topo-legend-item")).forEach(function (item) {
      var group = item.dataset.group, key = item.dataset.filter;
      var count = allNodes.filter(function (n) { return matches(n, group, key); }).length;
      item.querySelector(".topo-legend-count").textContent = count;
      item.classList.toggle("is-empty", count === 0);
      item.addEventListener("click", function () {
        if (count === 0) return;
        if (selected[group][key]) delete selected[group][key]; else selected[group][key] = true;
        item.setAttribute("aria-pressed", selected[group][key] ? "true" : "false");
        applyFilter();
      });
    });
    var reset = document.getElementById("topo-filter-reset");
    if (reset) reset.addEventListener("click", function () {
      selected = { kind: {}, prop: {}, status: {} };
      Array.prototype.slice.call(document.querySelectorAll(".topo-legend-item")).forEach(function (i) { i.setAttribute("aria-pressed", "false"); });
      applyFilter();
    });
  }

  function showNotes(data) {
    var box = document.getElementById("topology-notes");
    if (!box) return;
    var html = "";
    (data.warnings || []).forEach(function (w) {
      html += '<div role="alert" class="alert alert-warning alert-soft mb-3 text-sm">' + esc(w) + "</div>";
    });
    if (data.unmatched && data.unmatched.length) {
      html += '<div role="alert" class="alert alert-info alert-soft mb-3 text-sm">Nicht in UniFi gefunden (IP stimmt mit keinem Client überein): ' +
        esc(data.unmatched.join(", ")) + "</div>";
    }
    box.innerHTML = html;
  }

  function render(data) {
    if (!data.nodes.length) {
      document.getElementById("topology-panel").classList.add("hidden");
      document.getElementById("topology-empty").classList.remove("hidden");
      return;
    }
    lastData = data;
    showNotes(data);
    var byId = {};
    data.nodes.forEach(function (n) { byId[n.id] = n; n.children = []; n.parent = null; });
    data.edges.forEach(function (e) {
      var child = byId[e.from], parent = byId[e.to];
      if (!child || !parent) return;
      child.parent = parent;
      parent.children.push(child);
    });
    function byLabel(a, b) { return a.label.localeCompare(b.label, "de", { numeric: true }); }
    // Im Netzwerk nach Port-Nummer am Elternteil (ohne Port, z. B. WLAN, zuletzt).
    var parentPort = {};
    data.edges.forEach(function (e) { parentPort[e.from] = e.parentPort ? Number(e.parentPort) : null; });
    function byPort(a, b) {
      var pa = parentPort[a.id], pb = parentPort[b.id];
      var ha = pa !== null && pa !== undefined && !isNaN(pa), hb = pb !== null && pb !== undefined && !isNaN(pb);
      if (ha && hb && pa !== pb) return pa - pb;
      if (ha !== hb) return ha ? -1 : 1;
      return byLabel(a, b);
    }
    data.nodes.forEach(function (n) { n.children.sort(isNetworkView ? byPort : byLabel); });
    var roots = data.nodes.filter(function (n) { return !n.parent; });
    roots.sort(function (a, b) { return COLUMN[a.kind] - COLUMN[b.kind] || byLabel(a, b); });

    var horizontal = orientation === "horizontal";
    world.classList.toggle("topo-horizontal", horizontal);
    tree.innerHTML = roots.map(function (root) {
      var offset = horizontal ? 0 : offsetFor(COLUMN[root.kind]);
      return '<div class="topo-root" style="margin-left:' + offset + 'px">' + treeHtml(root) + "</div>";
    }).join("");

    allNodes = data.nodes;
    if (!legendReady) { initLegend(); legendReady = true; } else applyFilter();
    state.k = 1;
    apply();
    drawEdges(data.edges);
    fit();
    drawEdges(data.edges);
  }

  fetch(apiUrl, { credentials: "same-origin" })
    .then(function (response) {
      if (!response.ok) throw new Error("HTTP " + response.status);
      return response.json();
    })
    .then(render)
    .catch(function (error) { showError("Topologie konnte nicht geladen werden (" + error.message + ")"); });
})();
