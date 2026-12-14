/* Übersicht als 3D-Karte des Heimnetzes (home.html):
 *   Bereich (Plattform)  →  Maschine (Turm)  →  Dienst (Stockwerk)
 * Die Szene ist reines CSS-3D (Flächen als DOM-Elemente, siehe „Übersicht als
 * 3D-Karte“ in frontend/app.css); das Skript baut sie aus den Daten von
 * app/overview.py, führt die Kamera und füllt die Seitenleiste.
 *
 * Ebenen: Heimnetz → Bereich → Maschine → Dienst. Ein Klick fährt eine Ebene
 * hinein und blendet alles andere aus; mit jeder Ebene kommt mehr dazu
 * (Namen der Maschinen, dann der geöffnete Turm mit den Namen der Dienste).
 * „Zurück“ (Knopf über der Karte, Esc) geht eine Ebene hinaus.
 *
 * Datenpakete: wandernde Punkte auf den Leitungen (Mitte ↔ Bereich, im
 * gewählten Bereich bis zu jeder Maschine, am geöffneten Turm hinauf zu den
 * Diensten). Sie sind Schmuck — sie zeigen die Wege, keinen gemessenen Verkehr.
 * Zu deaktivierten oder nicht erreichbaren Zielen fließt nichts.
 *
 * Nicht Erfasstes: Was Proxmox, UniFi und Dockhand kennen, der Hub aber nicht
 * (app/discover.py, `data.discovered`), steht als durchsichtiges Kästchen dabei —
 * Maschinen als Turm, Container als Stockwerk. Ein Klick zeigt die Herkunft und
 * führt zum vorbelegten Formular. Zu ihnen fließt nichts.
 *
 * Gruppen: Plattformen derselben Art (ab zwei, z. B. Proxmox-Hosts) stehen nebeneinander
 * in einem gestrichelten Rahmen auf dem Boden (`families`).
 *
 * Leistung (CSS-3D zeichnet jede Fläche als eigene Ebene): Nicht Erfasstes steht auf der
 * ganzen Karte nur als gestrichelter Platz, Ausgeblendetes fällt nach dem Ausblenden ganz
 * aus der Szene (`setAway`), und beim Ziehen und Zoomen stehen die Lichter still.
 *
 * Maus: Zeigen = Info-Karte, Klick = hineinfahren. Finger: erster Tipp =
 * Info-Karte, zweiter Tipp auf dasselbe = hineinfahren.
 * Kein Framework, keine externe Bibliothek.
 */
(function () {
  var root = document.getElementById("h3d");
  if (!root) return;
  var stage = document.getElementById("h3d-stage");
  var world = document.getElementById("h3d-world");
  var panel = document.getElementById("h3d-panel");
  var tip = document.getElementById("h3d-tip");
  var search = document.getElementById("h3d-search");
  var data = JSON.parse(document.getElementById("h3d-data").textContent);
  var prefix = root.dataset.prefix || "";
  var reduceMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  // Maße der Szene in Pixeln (Welt-Koordinaten)
  var T = 54, GAP = 30, PAD = 34, PLAT_H = 12, BASE_H = 22, NODE_H = 36, ADDR_H = 8;
  var T_SMALL = 34, GAP_SMALL = 20;   // Bereiche mit vielen kleinen Geräten (Netzwerk) stehen dichter
  var FLOOR_H = 18, FLOOR_GAP = 4, OPEN_GAP = 14, MAX_FLOORS = 10, CORE_R = 80, CORE_H = 64, PLAT_GAP = 56;
  var GHOST_H = { node: NODE_H, router: 16, switch: 14, ap: 10, modem: 12, netdev: 12, client: 14, wifi: 10 };
  var PACKET_SPEED = 85;   // Pixel je Sekunde
  var PERSPECTIVE = 2600;  // wie .h3d-cam in app.css
  var CABLE_RUN = 56;       // so viel Boden bleibt zwischen Mitte und Plattform mindestens frei — dort liegen die Kabel
  var DEFAULT_YAW = -35, DEFAULT_PITCH = 56;
  var STATE_RANK = { error: 4, warn: 3, ok: 2, none: 1, off: 0 };
  var STATE_TEXT = { ok: "in Ordnung", warn: "Warnung", error: "Fehler", none: "nicht überwacht", off: "deaktiviert", ghost: "nicht erfasst" };
  var STATE_TONE = { ok: "bg-success/10 text-success", warn: "bg-warning/15 text-warning", error: "bg-error/10 text-error",
                     none: "bg-primary/10 text-primary", off: "bg-base-200 text-base-content/40" };
  var GHOST_TONE = "h3d-ghost-tone";
  var GROUP_ICON = { proxmox: "server", standalone: "box", loose: "unlink", external: "cloud", network: "network" };
  var GROUP_ORDER = { proxmox: 0, standalone: 1, loose: 2, external: 3, network: 4 };
  // Rahmen um Plattformen derselben Art (ab zwei): Name und wie die Mitglieder heißen
  var FAMILY = { proxmox: ["Proxmox", "Host", "Hosts"], standalone: ["Eigenständig", "Bereich", "Bereiche"],
                 loose: ["Ohne Maschine", "Bereich", "Bereiche"], external: ["Extern", "Bereich", "Bereiche"],
                 network: ["Netzwerk", "Netz", "Netze"] };
  var FRAME_PAD = 24;
  var KIND_ICON = { node: "server", lxc: "container", qemu: "box", docker: "container", server: "server", address: "unlink", host: "server",
                    router: "network", switch: "network", netdev: "network", ap: "wifi", modem: "wifi", client: "box", wifi: "smartphone" };

  // --- kleine Helfer ------------------------------------------------------------
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }
  function ico(name, cls) {
    var t = document.getElementById("h3d-ico-" + name);
    var svg = t ? t.content.firstElementChild.cloneNode(true) : el("span");
    if (cls) svg.setAttribute("class", cls + " shrink-0");
    return svg;
  }
  function hub(path) { return prefix + path; }
  function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }
  function plural(n, one, many) { return n + " " + (n === 1 ? one : many); }
  function worst(states) {
    return states.reduce(function (a, b) { return STATE_RANK[b] > STATE_RANK[a] ? b : a; }, "off");
  }
  function machineState(m) {
    return m.services.length || m.id ? worst([m.state].concat(m.services.map(function (s) { return s.state; }))) : "none";
  }
  function dot(state) { var d = el("span", "h3d-dot"); d.dataset.s = state; return d; }
  function mark(state) { return state === "ghost" ? el("span", "h3d-plus", "+") : dot(state); }
  function each(list, fn) { Array.prototype.forEach.call(list, fn); }

  var groups = data.groups;
  var groupById = {}, machineByKey = {}, groupOf = {}, towerEl = {}, platEl = {};

  // Nicht Erfasstes dazunehmen: Kästchen je Bereich (`g.ghosts`), Bereiche, die es nur dadurch gibt,
  // und Container je Maschine (`m.extra`). `g.items` / `m.floors` ist jeweils beides zusammen —
  // gezählt und bewertet wird weiter nur der Bestand (`g.machines`, `m.services`).
  var found = data.discovered || {};
  var showGhosts = true;
  try { showGhosts = localStorage.getItem("h3d-ghosts") !== "0"; } catch (e) { /* ohne Speicher */ }
  var ghostsOf = showGhosts ? (found.groups || {}) : {}, extraOf = showGhosts ? (found.services || {}) : {};
  if (showGhosts) (found.new_groups || []).forEach(function (g) {
    var at = 0;
    while (at < groups.length && GROUP_ORDER[groups[at].kind] <= GROUP_ORDER[g.kind]) at++;
    groups.splice(at, 0, { id: g.id, kind: g.kind, label: g.label, sub: g.sub, machines: [], node_machine: null,
                           counts: {}, services: 0, compact: !!g.compact, fresh: true });
  });
  // gleiche Art nebeneinander (der Ring verteilt der Reihe nach) — dann lässt sich jede Art umrahmen
  groups = groups.map(function (g, i) { return { g: g, i: i }; }).sort(function (a, b) {
    return ((GROUP_ORDER[a.g.kind] || 0) - (GROUP_ORDER[b.g.kind] || 0)) || a.i - b.i;
  }).map(function (x) { return x.g; });
  groups.forEach(function (g) {
    groupById[g.id] = g;
    g.ghosts = ghostsOf[g.id] || [];
    g.ghosts.forEach(function (m) { m.services = []; m.badges = []; m.reasons = []; m.state = "ghost"; });
    g.items = g.machines.concat(g.ghosts);
    g.items.forEach(function (m) {
      machineByKey[m.key] = m; groupOf[m.key] = g;
      m.extra = extraOf[m.key] || [];
      m.floors = m.services.concat(m.extra);
      m.worst = m.ghost ? "ghost" : machineState(m);
    });
  });
  function serviceOf(m, sid) {
    return m.floors.filter(function (s) { return String(s.id) === String(sid); })[0] || null;
  }

  // --- Anordnung: Plattformen im Ring um die Mitte ---------------------------------
  groups.forEach(function (g) {
    var n = Math.max(1, g.items.length);
    var rows = Math.max(1, Math.round(Math.sqrt(n / 1.5)));
    var cols = Math.ceil(n / rows);
    g.t = g.compact ? T_SMALL : T;
    g.gap = g.compact ? GAP_SMALL : GAP;
    g.cols = cols;
    g.w = PAD * 2 + cols * g.t + (cols - 1) * g.gap;
    g.d = PAD * 2 + rows * g.t + (rows - 1) * g.gap;
    g.r = Math.hypot(g.w, g.d) / 2 + 28;
    g.tall = PLAT_H + NODE_H + 40 + g.items.reduce(function (t, m) {
      return Math.max(t, Math.min(m.floors.length, MAX_FLOORS) * (FLOOR_H + FLOOR_GAP));
    }, 0);
  });
  // Jeder Bereich bekommt eine Richtung (Winkel nach Größe verteilt) und rückt so nah an die
  // Mitte, wie es geht, ohne die Mitte oder einen Nachbarn zu berühren.
  var total = groups.reduce(function (sum, g) { return sum + 2 * g.r; }, 0);
  var angle = groups.length ? Math.PI / 2 - (groups[0].r / total) * 2 * Math.PI : 0;  // erster Bereich vorn
  groups.forEach(function (g) {
    g.a = angle + (g.r / total) * 2 * Math.PI;
    angle += (2 * g.r / total) * 2 * Math.PI;
    g.dist = Math.abs(Math.cos(g.a)) * g.w / 2 + Math.abs(Math.sin(g.a)) * g.d / 2 + CORE_R + CABLE_RUN;
  });
  function place(g) { g.cx = Math.round(g.dist * Math.cos(g.a)); g.cy = Math.round(g.dist * Math.sin(g.a)); }
  function touching(a, b) {
    return Math.abs(a.cx - b.cx) < (a.w + b.w) / 2 + PLAT_GAP && Math.abs(a.cy - b.cy) < (a.d + b.d) / 2 + PLAT_GAP;
  }
  groups.forEach(place);
  for (var guard = 0; guard < 400; guard++) {
    var moved = false;
    for (var i = 0; i < groups.length; i++) {
      for (var j = i + 1; j < groups.length; j++) {
        if (!touching(groups[i], groups[j])) continue;
        groups[i].dist += 10; groups[j].dist += 10;
        place(groups[i]); place(groups[j]);
        moved = true;
      }
    }
    if (!moved) break;
  }
  groups.forEach(function (g) {
    // Punkt am Rand der Plattform, der Mitte zugewandt: dort kommen die Kabel an (Plattform-Koordinaten)
    var len = Math.hypot(g.cx, g.cy) || 1, ux = -g.cx / len, uy = -g.cy / len;
    var reach = Math.min(ux ? (g.w / 2) / Math.abs(ux) : Infinity, uy ? (g.d / 2) / Math.abs(uy) : Infinity);
    g.entry = [g.w / 2 + ux * reach, g.d / 2 + uy * reach];
  });
  // Gruppen: Plattformen derselben Art (ab zwei) bekommen einen gestrichelten Rahmen auf dem Boden —
  // die konvexe Hülle ihrer Ecken, mit Abstand und runden Ecken (Kreise um jede Ecke). Ein SVG-Pfad je
  // Gruppe, keine Animation: kostet beim Drehen so gut wie nichts.
  function hull(points) {
    points = points.slice().sort(function (a, b) { return a[0] - b[0] || a[1] - b[1]; });
    function cross(o, a, b) { return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0]); }
    var lower = [], upper = [];
    points.forEach(function (p) {
      while (lower.length >= 2 && cross(lower[lower.length - 2], lower[lower.length - 1], p) <= 0) lower.pop();
      lower.push(p);
    });
    points.slice().reverse().forEach(function (p) {
      while (upper.length >= 2 && cross(upper[upper.length - 2], upper[upper.length - 1], p) <= 0) upper.pop();
      upper.push(p);
    });
    return lower.slice(0, -1).concat(upper.slice(0, -1));
  }
  var families = [];
  Object.keys(FAMILY).forEach(function (kind) {
    var members = groups.filter(function (g) { return g.kind === kind; });
    if (members.length < 2) return;
    var pts = [];
    members.forEach(function (g) {
      [[-1, -1], [1, -1], [1, 1], [-1, 1]].forEach(function (c) {
        var x = g.cx + c[0] * g.w / 2, y = g.cy + c[1] * g.d / 2;
        for (var k = 0; k < 12; k++) {
          var a = k / 12 * 2 * Math.PI;
          pts.push([x + Math.cos(a) * FRAME_PAD, y + Math.sin(a) * FRAME_PAD]);
        }
      });
    });
    var shape = hull(pts);
    // Schild außen am Rahmen, in der Richtung der Gruppe von der Mitte aus — also zwischen den
    // Plattformen, nicht an einer Ecke, wo schon das Schild eines Bereichs steht
    var mx = 0, my = 0;
    members.forEach(function (g) { mx += g.cx; my += g.cy; });
    // (Strahl von der Mitte durch den Schwerpunkt der Gruppe, dort wo er den Rahmen verlässt)
    var far = null, best = -Infinity;
    shape.forEach(function (p, k) {
      var q = shape[(k + 1) % shape.length], ex = q[0] - p[0], ey = q[1] - p[1];
      var den = mx * ey - my * ex;
      if (Math.abs(den) < 1e-9) return;
      var t = (p[0] * ey - p[1] * ex) / den, u = (p[0] * my - p[1] * mx) / den;
      if (u >= 0 && u <= 1 && t > best) { best = t; far = [mx * t, my * t]; }
    });
    if (!far) far = shape[0];
    var box = shape.reduce(function (b, p) {
      return { x0: Math.min(b.x0, p[0]), y0: Math.min(b.y0, p[1]), x1: Math.max(b.x1, p[0]), y1: Math.max(b.y1, p[1]) };
    }, { x0: Infinity, y0: Infinity, x1: -Infinity, y1: -Infinity });
    families.push({ kind: kind, members: members, shape: shape, label: far,
                    rect: { cx: (box.x0 + box.x1) / 2, cy: (box.y0 + box.y1) / 2, w: box.x1 - box.x0, d: box.y1 - box.y0, tall: 0 } });
  });
  var bounds = { x0: -CORE_R, y0: -CORE_R, x1: CORE_R, y1: CORE_R };
  groups.map(function (g) { return g; }).concat(families.map(function (f) { return f.rect; })).forEach(function (g) {
    bounds.x0 = Math.min(bounds.x0, g.cx - g.w / 2); bounds.x1 = Math.max(bounds.x1, g.cx + g.w / 2);
    bounds.y0 = Math.min(bounds.y0, g.cy - g.d / 2); bounds.y1 = Math.max(bounds.y1, g.cy + g.d / 2);
  });
  var center = { x: (bounds.x0 + bounds.x1) / 2, y: (bounds.y0 + bounds.y1) / 2 };
  var extent = Math.hypot(bounds.x1 - bounds.x0, bounds.y1 - bounds.y0) / 2;

  // --- Szene bauen ----------------------------------------------------------------
  var svgNS = "http://www.w3.org/2000/svg";
  var packetSeed = 0;

  function cube(cls, height, z) {
    var c = el("div", "h3d-cube " + cls);
    c.style.setProperty("--h", height + "px");
    if (z) c.style.setProperty("--z", z + "px");
    ["t", "n", "s", "e", "w"].forEach(function (face) { c.appendChild(el("i", face)); });
    return c;
  }
  function flatSvg(cls) {
    var svg = document.createElementNS(svgNS, "svg");
    svg.setAttribute("class", cls);
    svg.setAttribute("width", "2");
    svg.setAttribute("height", "2");
    return svg;
  }
  function svgPath(d, cls) {
    var p = document.createElementNS(svgNS, "path");
    p.setAttribute("d", d);
    p.setAttribute("class", cls);
    return p;
  }
  function pathOf(points) {
    return points.map(function (p, i) { return (i ? "L" : "M") + Math.round(p[0]) + " " + Math.round(p[1]); }).join(" ");
  }
  function lengthOf(points) {
    var len = 0;
    for (var k = 1; k < points.length; k++) len += Math.hypot(points[k][0] - points[k - 1][0], points[k][1] - points[k - 1][1]);
    return len;
  }
  // Ein Datenpaket, das den Weg `points` entlangläuft (zurück = von der Maschine zur Mitte).
  function packet(points, back, offset) { return packetOn(pathOf(points), lengthOf(points), back, offset); }
  function packetOn(d, length, back, offset) {
    var p = el("div", "h3d-pkt" + (back ? " is-back" : ""));
    var duration = Math.max(1.2, length / PACKET_SPEED);
    packetSeed = (packetSeed * 7 + 3) % 11;
    p.style.offsetPath = 'path("' + d + '")';
    p.style.setProperty("--dur", duration.toFixed(2) + "s");
    p.style.setProperty("--delay", (-duration * (offset + packetSeed / 11 * 0.35)).toFixed(2) + "s");
    p.appendChild(el("i"));
    return p;
  }

  var floorSize = extent * 2 + 900;
  var floor = el("div", "h3d-floor");
  floor.style.cssText = "left:" + (center.x - floorSize / 2) + "px;top:" + (center.y - floorSize / 2) + "px;width:" +
    floorSize + "px;height:" + floorSize + "px";
  world.appendChild(floor);

  // Kabel Mitte ↔ Bereich: drei Stränge je Bereich, lose auf den Boden gelegt (jeder mit eigenem
  // Bogen, fest je Bereich). In ihnen laufen die Lichter — die Pakete folgen genau dem Kabel.
  var links = flatSvg("h3d-links");
  world.appendChild(links);
  var linkParts = [];   // alles, was zu einem Bereich gehört und mit ihm ausgeblendet wird
  function cable(g, gi, strand, strands) {
    var ex = g.cx - g.w / 2 + g.entry[0], ey = g.cy - g.d / 2 + g.entry[1];
    var len = Math.hypot(ex, ey) || 1, ux = ex / len, uy = ey / len, nx = -uy, ny = ux;
    var side = strand - (strands - 1) / 2;
    var seed = ((gi * 37 + strand * 53) % 17) / 17 - 0.5;
    var bow = (side * 0.85 + seed * 0.9) * Math.min(44, len * 0.2);
    var end = [ex + ux * 16 + nx * side * 5, ey + uy * 16 + ny * side * 5];   // endet knapp unter der Plattform
    var c1 = [ux * len * 0.32 + nx * bow, uy * len * 0.32 + ny * bow];
    var c2 = [ux * len * 0.7 - nx * bow * 0.75, uy * len * 0.7 - ny * bow * 0.75];
    function r(v) { return Math.round(v * 10) / 10; }
    return { d: "M0 0 C" + r(c1[0]) + " " + r(c1[1]) + " " + r(c2[0]) + " " + r(c2[1]) + " " + r(end[0]) + " " + r(end[1]),
             len: len * 1.05 + Math.abs(bow) * 0.5, plug: [ex, ey] };
  }
  families.forEach(function (f) {
    var frame = svgPath(pathOf(f.shape) + " Z", "h3d-frame");
    frame.setAttribute("data-kind", f.kind);
    links.insertBefore(frame, links.firstChild);   // unter den Kabeln
    var name = FAMILY[f.kind];
    var lbl = el("div", "h3d-frame-lbl");
    lbl.dataset.kind = f.kind;
    lbl.style.left = Math.round(f.label[0]) + "px";
    lbl.style.top = Math.round(f.label[1]) + "px";
    lbl.appendChild(ico(GROUP_ICON[f.kind] || "server", "size-3.5"));
    lbl.appendChild(el("span", "", name[0]));
    lbl.appendChild(el("small", "", plural(f.members.length, name[1], name[2])));
    world.appendChild(lbl);
  });
  function linkPart(g, node) { links.appendChild(node); linkParts.push({ gid: g.id, node: node }); return node; }
  groups.forEach(function (g, gi) {
    var wired = g.machines.length > 0;   // nur zu Erfasstem liegen echte Kabel, sonst eine gestrichelte Spur
    var strands = wired ? 3 : 1, ways = [];
    for (var k = 0; k < strands; k++) ways.push(cable(g, gi, k, strands));
    ways.forEach(function (way) { if (wired) linkPart(g, svgPath(way.d, "h3d-cable-sh")); });
    ways.forEach(function (way, k) {
      linkPart(g, svgPath(way.d, "h3d-cable" + (wired ? "" : " is-ghost"))).setAttribute("data-n", String(k));
      if (wired) linkPart(g, svgPath(way.d, "h3d-cable-hi"));
    });
    var plug = document.createElementNS(svgNS, "circle");
    plug.setAttribute("class", "h3d-plug" + (wired ? "" : " is-ghost"));
    plug.setAttribute("cx", Math.round(ways[0].plug[0])); plug.setAttribute("cy", Math.round(ways[0].plug[1])); plug.setAttribute("r", "7");
    linkPart(g, plug);
    var alive = g.machines.some(function (m) { return m.state !== "off"; });
    if (alive) linkPart(g, svgPath(ways[1].d, "h3d-link-flow"));
    var count = alive ? clamp(Math.ceil((g.machines.length + g.services) / 6), 1, 4) : 0;
    for (var n = 0; n < count; n++) {
      var way = ways[n % strands];
      var p = packetOn(way.d, way.len, n % 2 === 1, n / count);
      world.appendChild(p);
      linkParts.push({ gid: g.id, node: p });
    }
  });

  var core = el("div", "h3d-core");
  var rings = el("div", "h3d-core-rings");
  rings.appendChild(el("i"));
  rings.appendChild(el("i"));
  core.appendChild(rings);
  var spin = el("div", "h3d-core-spin");
  spin.appendChild(cube("", CORE_H, 14));
  core.appendChild(spin);
  var coreLabel = el("div", "h3d-lbl h3d-core-lbl");
  coreLabel.appendChild(ico("house", "size-3.5"));
  coreLabel.appendChild(el("span", "", "Heimnetz"));
  core.appendChild(coreLabel);
  world.appendChild(core);

  var towerIndex = 0;
  groups.forEach(function (g) {
    var plat = cube("h3d-plat", PLAT_H);
    plat.dataset.gid = g.id;
    plat.dataset.kind = g.kind;
    if (g.fresh) plat.dataset.ghost = "1";
    if (g.compact) plat.dataset.dense = "1";
    plat.style.left = (g.cx - g.w / 2) + "px";
    plat.style.top = (g.cy - g.d / 2) + "px";
    plat.style.width = g.w + "px";
    plat.style.height = g.d + "px";
    plat.insertBefore(el("i", "sh"), plat.firstChild);
    var top = el("div", "h3d-plat-top");
    plat.appendChild(top);

    // Leiterbahnen auf der Plattform: vom Rand (dort kommt die Leitung aus der Mitte an) durch die
    // Gänge zu jeder Maschine. `entry` ist der Punkt am Rand, `start` derselbe auf dem Randweg.
    var ringWay = PAD / 2, entry = g.entry;
    var start = [clamp(entry[0], ringWay, g.w - ringWay), clamp(entry[1], ringWay, g.d - ringWay)];
    var alongX = entry[1] < 1 || entry[1] > g.d - 1;   // Eintritt oben/unten: erst waagrecht laufen
    var traces = flatSvg("h3d-traces");
    top.appendChild(traces);

    g.items.forEach(function (m, i) {
      var col = i % g.cols, row = Math.floor(i / g.cols);
      var left = PAD + col * (g.t + g.gap), topY = PAD + row * (g.t + g.gap), midY = topY + g.t / 2;
      m.x = g.cx - g.w / 2 + left + g.t / 2;
      m.y = g.cy - g.d / 2 + midY;

      var aisleX = col ? left - g.gap / 2 : ringWay, aisleY = row ? topY - g.gap / 2 : ringWay;
      var way = alongX ? [entry, start, [aisleX, start[1]], [aisleX, midY], [left, midY]]
        : [entry, start, [start[0], aisleY], [aisleX, aisleY], [aisleX, midY], [left, midY]];
      var trace = svgPath(pathOf(way), "h3d-trace");
      trace.setAttribute("data-state", m.worst);
      trace.setAttribute("data-key", m.key);
      traces.appendChild(trace);
      if (m.ghost) {   // auf der ganzen Karte nur dieser Platz — das Kästchen erst im gewählten Bereich (Leistung)
        var slot = document.createElementNS(svgNS, "rect");
        slot.setAttribute("class", "h3d-ghost-slot");
        slot.setAttribute("x", left + 2); slot.setAttribute("y", topY + 2);
        slot.setAttribute("width", g.t - 4); slot.setAttribute("height", g.t - 4); slot.setAttribute("rx", "3");
        traces.appendChild(slot);
      }
      var flowing = !m.ghost && m.state !== "off" && m.reach !== "error";
      if (flowing) {
        var tp = packet(way, false, (i % 5) / 5);
        tp.dataset.key = m.key;
        top.appendChild(tp);
        if (m.services.length > 1) {
          var back = packet(way, true, ((i + 2) % 5) / 5);
          back.dataset.key = m.key;
          top.appendChild(back);
        }
      }

      var tw = el("div", "h3d-tw" + (m.ghost ? " is-ghost" : ""));
      tw.dataset.key = m.key;
      tw.dataset.state = m.worst;
      tw.style.cssText = "left:" + left + "px;top:" + topY + "px;width:" + g.t + "px;height:" + g.t + "px";
      tw.style.setProperty("--i", towerIndex++);
      if (m.ghost) tw.style.setProperty("--gi", i);   // wachsen beim Hineinfahren im Takt des Bereichs
      var body = el("div", "h3d-tw-body");
      body.appendChild(el("i", "h3d-glow"));
      body.appendChild(el("i", "h3d-ring"));
      var baseHeight = m.kind === "node" ? NODE_H : (m.kind === "address" ? ADDR_H : (m.ghost && GHOST_H[m.kind]) || BASE_H);
      var base = cube("h3d-base h3d-fill", baseHeight);
      base.dataset.state = m.state;
      base.dataset.kind = m.kind;
      body.appendChild(base);

      // Stockwerke: geschlossen dicht gestapelt (--zc), am geöffneten Turm auseinandergezogen (--zo),
      // damit neben jedes der Name des Dienstes passt.
      var z = baseHeight, zo = baseHeight;
      var riser = el("div", "h3d-riser");
      m.floors.slice(0, MAX_FLOORS).forEach(function (s, j) {
        var more = j === MAX_FLOORS - 1 && m.floors.length > MAX_FLOORS;
        var rest = m.floors.slice(j).filter(function (x) { return !x.ghost; });   // im letzten Stockwerk steckt der Rest
        var state = more ? (rest.length ? worst(rest.map(function (x) { return x.state; })) : "ghost") : (s.ghost ? "ghost" : s.state);
        var fl = cube("h3d-fl" + (more ? " is-more" : "") + (state === "ghost" ? " is-ghost" : ""), FLOOR_H);
        fl.style.setProperty("--zc", (z + FLOOR_GAP) + "px");
        fl.style.setProperty("--zo", (zo + OPEN_GAP) + "px");
        fl.style.setProperty("--j", j);
        fl.dataset.state = state;
        var name = el("div", "h3d-slbl" + (state === "ghost" ? " is-ghost" : ""));
        name.style.setProperty("--z", (zo + OPEN_GAP + FLOOR_H / 2) + "px");
        name.appendChild(mark(state));
        if (more) {
          name.appendChild(el("span", "", "+ " + (m.floors.length - j) + " weitere"));
        } else {
          fl.dataset.sid = s.id;
          name.dataset.sid = s.id;
          name.appendChild(el("span", "", s.short));
          if (s.port) name.appendChild(el("small", "", ":" + s.port));
          if (flowing && !s.ghost && s.state !== "off" && s.reach !== "error") {   // am geöffneten Turm: Pakete hinauf zum Dienst
            var up = el("div", "h3d-pkt h3d-pkt-up");
            var height = zo + OPEN_GAP + FLOOR_H / 2;
            up.style.setProperty("--rz", height + "px");
            up.style.setProperty("--dur", Math.max(0.9, height / 60).toFixed(2) + "s");
            up.style.setProperty("--delay", (-j * 0.37).toFixed(2) + "s");
            up.appendChild(el("i"));
            riser.appendChild(up);
          }
        }
        body.appendChild(fl);
        body.appendChild(name);
        z += FLOOR_GAP + FLOOR_H;
        zo += OPEN_GAP + FLOOR_H;
      });
      m.tallOpen = zo;
      if (riser.children.length) {
        var pole = el("i", "h3d-riser-line");
        pole.style.height = zo + "px";
        pole.style.top = (-zo) + "px";
        riser.insertBefore(pole, riser.firstChild);
        body.appendChild(riser);
      }

      var lift = el("div", "h3d-lift");   // hebt das Schild weich mit an, wenn der Turm aufgeht
      lift.style.setProperty("--zc", (z + 12) + "px");
      lift.style.setProperty("--zo", (zo + 20) + "px");
      var label = el("div", "h3d-lbl" + (m.ghost ? " is-ghost" : ""));
      label.appendChild(mark(m.worst));
      label.appendChild(el("span", "", m.short));
      if (m.services.length) label.appendChild(el("small", "h3d-more-g", plural(m.services.length, "Dienst", "Dienste")));
      else if (m.extra.length) label.appendChild(el("small", "h3d-more-g", m.extra.length + " Container"));
      label.appendChild(el("small", "h3d-more-m", m.kind_label + (m.address && m.address !== m.short ? " · " + m.address : "")));
      lift.appendChild(label);
      body.appendChild(lift);
      tw.appendChild(body);
      top.appendChild(tw);
      towerEl[m.key] = tw;
    });

    var glabel = el("div", "h3d-glbl");
    glabel.appendChild(ico(GROUP_ICON[g.kind] || "server", "size-4"));
    glabel.appendChild(el("span", "", g.label));
    glabel.appendChild(el("small", "", g.machines.length + (g.ghosts.length ? " + " + g.ghosts.length : "")));
    top.appendChild(glabel);
    world.appendChild(plat);
    platEl[g.id] = plat;
  });

  // Erfasste Türme wachsen nur beim ersten Aufbau hoch — nicht jedes Mal, wenn sie nach dem Hineinfahren
  // zurück in die Szene kommen (nicht Erfasstes wächst dagegen bei jedem Hineinfahren).
  world.addEventListener("animationend", function (e) {
    if (e.animationName === "h3d-rise" && e.target.classList.contains("h3d-tw")) e.target.classList.add("is-up");
  });

  // --- Kamera ---------------------------------------------------------------------
  var cam = { yaw: DEFAULT_YAW, pitch: DEFAULT_PITCH, zoom: 1, tx: center.x, ty: center.y,
              ox: 50, oy: stage.clientHeight * 0.54 };
  var animTimer = null;

  // Kamera-Einstellung, bei der die Rechtecke (Welt-Koordinaten, mit Platz für die Türme) um `mid`
  // in die Bühne passen: Zoom und die Höhe des Drehpunkts (damit oben und unten gleich viel Rand bleibt).
  function fit(rects, mid, limit, below) {
    var yaw = cam.yaw * Math.PI / 180, pitch = cam.pitch * Math.PI / 180;
    var w = stage.clientWidth, h = stage.clientHeight, sx, up, down;
    // `zoom` = Schätzung, für die die Perspektive eingerechnet wird: was vorn liegt, erscheint größer
    // (sonst ragt bei einer großen Karte die vordere Ecke aus dem Bild).
    function measure(zoom) {
      sx = 1; up = 1; down = 1;
      rects.forEach(function (r) {
        [[-1, -1], [1, -1], [1, 1], [-1, 1]].forEach(function (c) {
          var x = r.cx + c[0] * r.w / 2 - mid.x, y = r.cy + c[1] * r.d / 2 - mid.y;
          var ry = x * Math.sin(yaw) + y * Math.cos(yaw);
          var near = PERSPECTIVE / (PERSPECTIVE - clamp(ry * Math.sin(pitch) * zoom, -1400, 1400));
          var py = ry * Math.cos(pitch) * near;
          sx = Math.max(sx, Math.abs(x * Math.cos(yaw) - y * Math.sin(yaw)) * near + 50);
          down = Math.max(down, py + (below == null ? 100 : below));   // unten Platz für das Schild des Bereichs und die Legende
          up = Math.max(up, (r.tall || 0) * Math.sin(pitch) * near - py);
        });
      });
      return clamp(Math.min(w * 0.96 / (2 * sx), (h - 70) / (up + down)), 0.2, limit || 1.7);
    }
    var zoom = measure(measure(0));
    return { zoom: zoom, ox: 50, oy: clamp((h + 40 + (up - down) * zoom) / 2, h * 0.3, h * 0.78), tx: mid.x, ty: mid.y };
  }
  var coreRect = { cx: 0, cy: 0, w: CORE_R, d: CORE_R, tall: 150 };
  function groupRect(g) { return { cx: g.cx, cy: g.cy, w: g.w, d: g.d, tall: g.tall }; }
  function homeView() { return fit(groups.map(groupRect).concat(families.map(function (f) { return f.rect; }), [coreRect]), center); }
  function apply() {
    world.style.setProperty("--h3d-yaw", cam.yaw + "deg");
    world.style.setProperty("--h3d-pitch", cam.pitch + "deg");
    world.style.setProperty("--h3d-zoom", cam.zoom);
    world.style.setProperty("--h3d-tx", cam.tx + "px");
    world.style.setProperty("--h3d-ty", cam.ty + "px");
    world.style.setProperty("--h3d-ox", cam.ox + "%");
    world.style.setProperty("--h3d-oy", cam.oy + "px");
    world.style.setProperty("--h3d-ls", clamp(Math.pow(1 / cam.zoom, 0.7), 0.62, 2.2));
    world.classList.toggle("is-far", cam.zoom < 0.42);   // von weit weg nur noch die Schilder der Bereiche
    // Schild des Bereichs an die Ecke, die der Kamera am nächsten ist
    var rad = cam.yaw * Math.PI / 180, sin = Math.sin(rad), cos = Math.cos(rad);
    var best = "sw", bestY = -Infinity;
    [["sw", -1, 1], ["se", 1, 1], ["ne", 1, -1], ["nw", -1, -1]].forEach(function (c) {
      var y = c[1] * sin + c[2] * cos;
      if (y > bestY) { bestY = y; best = c[0]; }
    });
    world.dataset.corner = best;
  }
  // Während die Kamera von Hand bewegt wird (Ziehen, Rad, zwei Finger), stehen die Lichter still.
  var movingTimer = null;
  function moving() {
    if (!movingTimer) world.classList.add("is-moving");
    clearTimeout(movingTimer);
    movingTimer = setTimeout(function () { movingTimer = null; world.classList.remove("is-moving"); }, 180);
  }
  function moveTo(target, animate) {
    Object.keys(target).forEach(function (k) { cam[k] = target[k]; });
    clearTimeout(animTimer);
    if (animate && !reduceMotion) {
      world.classList.add("is-anim");
      animTimer = setTimeout(function () { world.classList.remove("is-anim"); }, 900);
    } else {
      world.classList.remove("is-anim");
    }
    apply();
  }
  function saveAngles() {
    try { localStorage.setItem("h3d-cam", JSON.stringify({ yaw: cam.yaw, pitch: cam.pitch })); } catch (e) { /* ohne Speicher */ }
  }

  // --- Auswahl: welche Ebene, was ist zu sehen ------------------------------------------
  var sel = { gid: null, key: null, sid: null };

  function currentView() {
    if (sel.key) {   // der geöffnete Turm, links der Mitte — rechts stehen die Namen der Dienste
      var m = machineByKey[sel.key];
      var view = fit([{ cx: m.x, cy: m.y, w: T, d: T, tall: PLAT_H + m.tallOpen + 70 }], { x: m.x, y: m.y }, 2.1, 70);
      view.ox = m.floors.length ? (stage.clientWidth < 560 ? 28 : 40) : 50;
      return view;
    }
    if (sel.gid) {
      var g = groupById[sel.gid];
      return fit([groupRect(g)], { x: g.cx, y: g.cy }, 1.6);
    }
    return homeView();
  }
  // Ausblenden: erst durchsichtig (weicher Übergang), danach ganz aus der Szene (`is-gone`, display: none) —
  // im 3D-Kontext kosten auch unsichtbare Flächen Rechenzeit. Zurück geht es umgekehrt: erst wieder in die
  // Szene, ein Layout später sichtbar, damit der Übergang greift.
  var shown = [];
  function setAway(node, on) {
    if (on === node.classList.contains("is-away")) return;
    clearTimeout(node._gone);
    if (on) {
      node.classList.add("is-away");
      node._gone = setTimeout(function () { node.classList.add("is-gone"); }, reduceMotion ? 0 : 500);
    } else if (node.classList.contains("is-gone")) {
      node.classList.remove("is-gone");
      shown.push(node);
    } else {
      node.classList.remove("is-away");
    }
  }
  function showBack() {
    if (!shown.length) return;
    world.getBoundingClientRect();   // die zurückgeholten Teile einmal ins Layout, dann einblenden
    shown.forEach(function (node) { node.classList.remove("is-away"); });
    shown = [];
  }
  function markScene() {
    world.dataset.level = sel.key ? "machine" : (sel.gid ? "group" : "home");
    Object.keys(platEl).forEach(function (id) {
      var plat = platEl[id];
      plat.classList.toggle("is-focus", id === sel.gid);
      plat.classList.toggle("is-sel", id === sel.gid && !sel.key);
      setAway(plat, !!sel.gid && id !== sel.gid);
      each(plat.querySelectorAll(".h3d-plat-top > .h3d-pkt, .h3d-trace"), function (node) {
        var key = node.getAttribute("data-key");
        node.classList.toggle("is-away", !!sel.key && key !== sel.key);
      });
    });
    linkParts.forEach(function (part) { setAway(part.node, !!sel.gid && part.gid !== sel.gid); });
    Object.keys(towerEl).forEach(function (key) {
      var tw = towerEl[key];
      tw.classList.toggle("is-sel", key === sel.key);
      tw.classList.toggle("is-open", key === sel.key);
      setAway(tw, !!sel.key && key !== sel.key && groupOf[key].id === sel.gid);
      each(tw.querySelectorAll(".h3d-fl, .h3d-slbl"), function (node) {
        node.classList.toggle("is-sel", key === sel.key && sel.sid != null && node.dataset.sid === String(sel.sid));
      });
    });
    showBack();
  }
  function setHash() {
    var hash = sel.key ? "#m=" + encodeURIComponent(sel.key) + (sel.sid != null ? "&s=" + sel.sid : "")
      : (sel.gid ? "#g=" + encodeURIComponent(sel.gid) : "");
    try { history.replaceState(null, "", location.pathname + location.search + hash); } catch (e) { /* egal */ }
  }

  // „Zurück“ über der Karte: erscheint, sobald man hineingefahren ist
  var backButton = null;
  function goBack() {
    if (sel.sid != null) showMachine(sel.key);
    else if (sel.key) showGroup(sel.gid);
    else if (sel.gid) showHome();
  }
  function updateBack() {
    var target = sel.sid != null ? machineByKey[sel.key].short : (sel.key ? groupById[sel.gid].label : (sel.gid ? "Heimnetz" : null));
    if (!target) {
      if (backButton) { backButton.remove(); backButton = null; }
      return;
    }
    if (!backButton) {
      backButton = el("div", "h3d-overlay h3d-back");
      var b = el("button", "btn btn-sm");
      b.type = "button";
      b.addEventListener("click", goBack);
      backButton.appendChild(b);
      stage.appendChild(backButton);
    }
    var button = backButton.firstChild;
    button.textContent = "";
    button.title = "Eine Ebene zurück (Esc)";
    button.appendChild(ico("arrow-left", "size-4"));
    button.appendChild(el("span", "truncate", "Zurück: " + target));
  }
  function select(next, animate) {
    sel = next;
    armed = null;
    hideTip();
    markScene(); setHash(); updateBack();
    moveTo(currentView(), animate !== false);
  }

  // --- Seitenleiste ------------------------------------------------------------------
  function badge(b) {
    var node = el(b.href || b.href_hub ? "a" : "span", "badge badge-soft badge-sm gap-1.5 whitespace-nowrap font-medium badge-" + b.tone);
    if (b.href) { node.href = b.href; node.target = "_blank"; node.rel = "noopener"; }
    if (b.href_hub) node.href = hub(b.href_hub);
    if (b.title) node.title = b.title;
    var s = el("span", "status status-" + b.tone);
    node.appendChild(s);
    node.appendChild(document.createTextNode(b.label));
    return node;
  }
  function crumbs(items) {
    var nav = el("nav", "flex min-w-0 flex-wrap items-center gap-1 text-xs text-base-content/60");
    items.forEach(function (item, i) {
      if (i) nav.appendChild(ico("chevron-right", "size-3 opacity-50"));
      if (item.go) {
        var b = el("button", "truncate rounded px-1 py-0.5 hover:bg-base-200 hover:text-primary cursor-pointer", item.label);
        b.type = "button";
        b.addEventListener("click", item.go);
        nav.appendChild(b);
      } else {
        nav.appendChild(el("span", "truncate px-1 py-0.5 font-medium text-base-content", item.label));
      }
    });
    return nav;
  }
  function head(iconName, tone, title, sub, trail) {
    var box = el("div", "border-b border-base-300 px-4 pt-3.5 pb-4");
    if (trail) box.appendChild(crumbs(trail));
    var row = el("div", "mt-2.5 flex items-start gap-3");
    var badgeBox = el("span", "grid size-10 shrink-0 place-items-center rounded-xl " + tone);
    badgeBox.appendChild(ico(iconName, "size-5"));
    row.appendChild(badgeBox);
    var text = el("div", "min-w-0");
    text.appendChild(el("div", "text-base leading-snug font-semibold break-words", title));
    if (sub) text.appendChild(el("div", "mt-0.5 text-xs text-base-content/60 break-words", sub));
    row.appendChild(text);
    box.appendChild(row);
    return box;
  }
  function section(text, count) {
    var s = el("div", "h3d-section", text);
    if (count != null) s.appendChild(el("span", "ml-1.5 opacity-70", "· " + count));
    return s;
  }
  function row(opts) {
    var r = el(opts.href ? "a" : "button", "h3d-row" + (opts.cls ? " " + opts.cls : ""));
    if (opts.href) r.href = opts.href; else r.type = "button";
    if (opts.go) r.addEventListener("click", opts.go);
    if (opts.lead) r.appendChild(opts.lead);
    var text = el("span", "min-w-0 flex-1");
    text.appendChild(el("span", "block truncate text-sm font-medium", opts.title));
    if (opts.sub) text.appendChild(el("span", "block truncate text-xs text-base-content/55", opts.sub));
    if (opts.extra) text.appendChild(opts.extra);
    r.appendChild(text);
    if (opts.trail) r.appendChild(opts.trail);
    else r.appendChild(ico("chevron-right", "h3d-chev size-4"));
    return r;
  }
  function toneBox(iconName, cls) {
    var b = el("span", "grid size-8 shrink-0 place-items-center rounded-lg " + cls);
    b.appendChild(ico(iconName, "size-4"));
    return b;
  }
  function bar(counts) {
    var sum = 0, b = el("span", "h3d-bar mt-1.5");
    Object.keys(counts).forEach(function (k) { sum += counts[k]; });
    ["error", "warn", "ok", "none", "off"].forEach(function (k) {
      if (!counts[k]) return;
      var seg = el("i");
      seg.style.width = (100 * counts[k] / sum) + "%";
      seg.style.background = "var(--s-" + k + ")";
      seg.title = counts[k] + " × " + STATE_TEXT[k];
      b.appendChild(seg);
    });
    return b;
  }
  function render(parts) {
    panel.textContent = "";
    var wrap = el("div", "h3d-panel-in flex min-h-0 flex-1 flex-col");
    var scroll = el("div", "h3d-panel-scroll");
    parts.forEach(function (p, i) { (i === 0 ? wrap : scroll).appendChild(p); });
    wrap.appendChild(scroll);
    panel.appendChild(wrap);
    return scroll;
  }
  function note(text) { return el("p", "px-2.5 py-3 text-sm text-base-content/60", text); }
  function actionLink(box, href, iconName, label, cls, external) {
    if (!href) return;
    var a = el("a", cls);
    a.href = external ? href : hub(href);
    if (external) { a.target = "_blank"; a.rel = "noopener"; }
    a.appendChild(ico(iconName, "size-3.5"));
    a.appendChild(document.createTextNode(label));
    box.appendChild(a);
  }
  // Knopf, der etwas auslöst (POST) und danach zur Übersicht zurückführt
  function actionPost(box, href, iconName, label, cls, question) {
    if (!href) return;
    var form = el("form", "");
    form.method = "post";
    form.action = hub(href);
    var next = el("input", "");
    next.type = "hidden"; next.name = "next"; next.value = "home";
    form.appendChild(next);
    var button = el("button", cls);
    button.type = "submit";
    button.appendChild(ico(iconName, "size-3.5"));
    button.appendChild(document.createTextNode(label));
    form.appendChild(button);
    form.addEventListener("submit", function (e) { if (question && !window.confirm(question)) e.preventDefault(); });
    box.appendChild(form);
  }
  function facts(pairs) {
    var list = el("dl", "mx-2.5 mt-1 grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1.5 text-sm");
    pairs.forEach(function (pair) {
      if (pair[1] == null || pair[1] === "") return;
      list.appendChild(el("dt", "text-base-content/55", pair[0]));
      var value = el("dd", "min-w-0 break-words" + (pair[2] ? " font-mono text-xs leading-5" : ""));
      if (pair[1].nodeType) value.appendChild(pair[1]); else value.textContent = pair[1];
      list.appendChild(value);
    });
    return list;
  }
  // Abhängigkeiten (app/dependencies.py): Kurznamen, durch Komma getrennt
  function shortNames(list) {
    return list && list.length ? list.map(function (x) { return x.short; }).join(", ") : null;
  }
  // Dienst: Image-Update (Dockhand) und neue Version (GitHub) sind zwei verschiedene Meldungen
  function imageUpdate(s) { return s.image_update != null ? s.image_update : s.has_update; }
  function releaseText(gh) {
    if (gh.has_update) return gh.latest + " verfügbar (installiert " + gh.installed + ")";
    return gh.latest ? "aktuell (" + (gh.installed || gh.latest) + ")" : "noch nicht geprüft";
  }
  function releaseLink(gh) {
    var box = el("span", "");
    var a = el("a", "link link-hover", gh.repo);
    a.href = gh.has_update ? gh.release_url : gh.url;
    a.target = "_blank";
    a.rel = "noopener";
    box.appendChild(a);
    box.appendChild(document.createTextNode(" — " + releaseText(gh)));
    return box;
  }
  function stateText(state) {
    var box = el("span", "inline-flex items-center gap-1.5");
    box.appendChild(dot(state));
    box.appendChild(document.createTextNode(STATE_TEXT[state]));
    return box;
  }
  function open(key, sid) {   // Ziel aus Liste, Suche oder Adresse
    if (sid != null && machineByKey[key] && serviceOf(machineByKey[key], sid)) showService(key, sid);
    else showMachine(key);
  }

  function showHome(animate) {
    select({ gid: null, key: null, sid: null }, animate);
    var st = data.stats;
    var parts = [head("house", "bg-primary/10 text-primary", "Heimnetz",
      plural(st.machines, "Maschine", "Maschinen") + " · " + plural(st.services, "Dienst", "Dienste") + " · " +
      plural(st.groups, "Bereich", "Bereiche"))];
    if (!groups.length) {
      parts.push(note(found.configured && found.loaded === false
        ? "Noch keine Einträge. Proxmox und UniFi werden gerade gelesen — was sie kennen, erscheint gleich hier zum Hinzufügen."
        : "Noch keine Einträge. Leg eine Maschine oder einen Dienst an — oder übernimm den Bestand aus Proxmox, NPM und Pi-hole."));
      var actions = el("div", "flex flex-wrap gap-2 px-2.5");
      actionLink(actions, "/entries/new?type=host", "plus", "Maschine", "btn btn-primary btn-sm");
      actionLink(actions, "/adopt", "import", "Übernahme", "btn btn-sm");
      parts.push(actions);
      render(parts);
      return;
    }
    if (data.attention.length) {
      parts.push(section("Handlungsbedarf", st.attention));
      data.attention.forEach(function (a) {
        parts.push(row({
          lead: toneBox(a.state === "error" ? "circle-alert" : "triangle-alert",
            a.state === "error" ? "bg-error/10 text-error" : "bg-warning/15 text-warning"),
          title: a.name, sub: a.what + " · " + a.reason,
          go: function () { open(a.key, a.service); }
        }));
      });
      if (data.attention_more) {
        var more = el("a", "block px-2.5 py-1.5 text-xs text-base-content/60 hover:text-primary", "… und " + data.attention_more + " weitere in der Liste");
        more.href = hub("/list");
        parts.push(more);
      }
    } else {
      var fine = el("div", "mx-1 mt-3 flex items-center gap-2.5 rounded-xl bg-success/10 px-3 py-2.5 text-sm text-success");
      fine.appendChild(ico("circle-check", "size-4"));
      fine.appendChild(el("span", "text-base-content", "Kein Handlungsbedarf — nichts offline, keine Updates offen."));
      parts.push(fine);
    }
    var ghostCount = 0, extraCount = 0;
    groups.forEach(function (g) {
      ghostCount += g.ghosts.length;
      g.items.forEach(function (m) { extraCount += m.extra.length; });
    });
    if (ghostCount || extraCount) {
      var info = el("div", "h3d-ghost-note mx-1 mt-3 flex items-start gap-2.5 rounded-xl px-3 py-2.5 text-sm");
      info.appendChild(ico("scan-search", "mt-0.5 size-4"));
      info.appendChild(el("span", "", "Nicht erfasst: " + [ghostCount ? plural(ghostCount, "Maschine", "Maschinen") : null,
        extraCount ? extraCount + " Container" : null].filter(Boolean).join(" und ") +
        ". Sie stehen als gestrichelte Plätze in der Karte — im Bereich als durchsichtige Kästchen, anklicken zum Hinzufügen."));
      parts.push(info);
    }
    parts.push(section("Bereiche", groups.length));
    groups.forEach(function (g) {
      var sub = g.fresh ? "noch nichts erfasst"
        : plural(g.machines.length, "Maschine", "Maschinen") + " · " + plural(g.services, "Dienst", "Dienste");
      parts.push(row({
        lead: toneBox(GROUP_ICON[g.kind] || "server", g.fresh ? GHOST_TONE : "bg-base-200 text-base-content/70"),
        title: g.label,
        sub: sub + (g.ghosts.length ? " · " + g.ghosts.length + " nicht erfasst" : ""),
        extra: g.fresh ? null : bar(g.counts),
        go: function () { showGroup(g.id); }
      }));
    });
    render(parts);
  }

  function showGroup(gid, animate) {
    var g = groupById[gid];
    if (!g) return showHome(animate);
    select({ gid: gid, key: null, sid: null }, animate);
    var parts = [head(GROUP_ICON[g.kind] || "server", "bg-primary/10 text-primary", g.label, g.sub,
      [{ label: "Heimnetz", go: function () { showHome(); } }, { label: g.label }])];
    if (g.machines.length || !g.ghosts.length) parts.push(section("Maschinen", g.machines.length));
    g.machines.forEach(function (m) {
      var lead = toneBox(KIND_ICON[m.kind] || "server", m.key === g.node_machine ? "bg-primary/10 text-primary" : "bg-base-200 text-base-content/70");
      var info = el("span", "flex shrink-0 items-center gap-2");
      info.appendChild(dot(m.worst));
      info.appendChild(ico("chevron-right", "h3d-chev size-4"));
      parts.push(row({
        lead: lead, title: m.short,
        sub: (m.address && m.address !== m.short ? m.address + " · " : "") + (m.services.length ? plural(m.services.length, "Dienst", "Dienste") : m.kind_label),
        trail: info, go: function () { showMachine(m.key); }
      }));
    });
    if (g.ghosts.length) {
      parts.push(section("Nicht erfasst", g.ghosts.length));
      g.ghosts.forEach(function (m) { parts.push(ghostRow(m)); });
    }
    render(parts);
  }

  // --- Nicht Erfasstes: Zeilen und Einzelheiten ---------------------------------------------
  function plusTrail() {
    var t = el("span", "flex shrink-0 items-center text-base-content/45");
    t.appendChild(ico("plus", "size-4"));
    return t;
  }
  function ghostRow(m) {
    return row({
      lead: toneBox(KIND_ICON[m.kind] || "box", GHOST_TONE), title: m.short,
      sub: m.kind_label + (m.address && m.address !== m.short ? " · " + m.address : "") +
        (m.extra.length ? " · " + m.extra.length + " Container" : ""),
      trail: plusTrail(), go: function () { showMachine(m.key); }
    });
  }
  function containerRow(m, s) {
    var line = row({
      lead: toneBox("container", GHOST_TONE), title: s.name,
      sub: (s.port ? ":" + s.port + " · " : "") + (s.image || "Container"),
      trail: plusTrail(), go: function () { showService(m.key, s.id); }
    });
    function hot(on) {
      each(towerEl[m.key].querySelectorAll(".h3d-fl, .h3d-slbl"), function (node) {
        node.classList.toggle("is-hot", on && node.dataset.sid === String(s.id));
      });
    }
    line.addEventListener("mouseenter", function () { hot(true); });
    line.addEventListener("mouseleave", function () { hot(false); });
    return line;
  }
  function ghostFacts(list) { return facts(list.map(function (f) { return [f[0], f[1], f[2]]; })); }
  function showGhost(m, g, animate) {
    select({ gid: g.id, key: m.key, sid: null }, animate);
    var top = head(KIND_ICON[m.kind] || "box", GHOST_TONE, m.name, "Nicht erfasst · " + m.kind_label + " · " + m.source,
      [{ label: "Heimnetz", go: function () { showHome(); } }, { label: g.label, go: function () { showGroup(g.id); } }, { label: m.short }]);
    top.appendChild(el("p", "mt-2.5 text-xs text-base-content/60",
      m.source + " kennt dieses Gerät, im Hub steht es noch nicht. „Hinzufügen“ öffnet das Formular mit diesen Angaben — gesichert wird erst dort."));
    var actions = el("div", "mt-3.5 flex flex-wrap gap-2");
    actionLink(actions, m.add, "plus", "Maschine hinzufügen", "btn btn-primary btn-sm");
    top.appendChild(actions);
    var parts = [top, section("Angaben"), ghostFacts(m.facts)];
    if (m.extra.length) {
      parts.push(section("Container", m.extra.length));
      m.extra.forEach(function (s) { parts.push(containerRow(m, s)); });
    }
    render(parts);
  }
  function showGhostService(m, s, g, animate) {
    select({ gid: g.id, key: m.key, sid: s.id }, animate);
    var top = head("container", GHOST_TONE, s.name, "Nicht erfasst · Container auf " + m.short + (s.port ? " · Port " + s.port : ""),
      [{ label: "Heimnetz", go: function () { showHome(); } }, { label: g.label, go: function () { showGroup(g.id); } },
       { label: m.short, go: function () { showMachine(m.key); } }, { label: s.short }]);
    top.appendChild(el("p", "mt-2.5 text-xs text-base-content/60", m.ghost
      ? "Weder der Container noch seine Maschine stehen im Hub. Am besten zuerst die Maschine hinzufügen — der Dienst hängt dann an ihr."
      : "Der Container läuft auf dieser Maschine, ist aber noch kein Dienst im Hub. „Hinzufügen“ öffnet das Formular, mit dem Container verknüpft."));
    var actions = el("div", "mt-3.5 flex flex-wrap gap-2");
    if (m.ghost) {
      var first = el("button", "btn btn-primary btn-sm");
      first.type = "button";
      first.appendChild(ico("arrow-left", "size-3.5"));
      first.appendChild(document.createTextNode("Zur Maschine"));
      first.addEventListener("click", function () { showMachine(m.key); });
      actions.appendChild(first);
    }
    actionLink(actions, s.add, "plus", "Als Dienst hinzufügen", m.ghost ? "btn btn-sm" : "btn btn-primary btn-sm");
    top.appendChild(actions);
    var machineLink = el("button", "link link-hover cursor-pointer text-left", m.name);
    machineLink.type = "button";
    machineLink.addEventListener("click", function () { showMachine(m.key); });
    var parts = [top, section("Angaben"), facts([
      ["Image", s.image, true],
      ["Port", s.port ? String(s.port) + " (veröffentlicht)" : "keiner veröffentlicht"],
      ["Zustand", s.status],
      ["Ziel", (s.address || "") + (s.port ? ":" + s.port : ""), true],
      ["Umgebung", s.environment],
      ["Quelle", s.source],
      ["Maschine", machineLink],
      ["Bereich", g.label]
    ])];
    var others = m.extra.filter(function (x) { return x.id !== s.id; });
    if (others.length) {
      parts.push(section("Weitere nicht erfasste Container", others.length));
      others.forEach(function (x) { parts.push(containerRow(m, x)); });
    }
    render(parts);
  }

  function showMachine(key, animate) {
    var m = machineByKey[key];
    if (!m) return showHome(animate);
    var g = groupOf[key];
    if (m.ghost) return showGhost(m, g, animate);
    select({ gid: g.id, key: key, sid: null }, animate);

    var top = head(KIND_ICON[m.kind] || "server", m.kind === "node" ? "bg-primary/10 text-primary" : "bg-base-200 text-base-content/70",
      m.name, m.kind_label + (m.address && m.address !== m.name ? " · " + m.address : ""),
      [{ label: "Heimnetz", go: function () { showHome(); } }, { label: g.label, go: function () { showGroup(g.id); } }, { label: m.short }]);
    if (m.badges.length) {
      var badges = el("div", "mt-3 flex flex-wrap gap-1.5");
      m.badges.forEach(function (b) { badges.appendChild(badge(b)); });
      top.appendChild(badges);
    }
    if (m.note) top.appendChild(el("p", "mt-2.5 text-xs text-base-content/60", m.note));
    var actions = el("div", "mt-3.5 flex flex-wrap gap-2");
    actionLink(actions, m.hub, "pencil", "Maschine öffnen", "btn btn-primary btn-sm");
    actionLink(actions, m.ansible, "play", "Ansible", "btn btn-sm");
    actionPost(actions, m.wake, "power", "Aufwecken", "btn btn-sm", m.short + " jetzt aufwecken (Wake-on-LAN)?");
    actionLink(actions, m.new_service, "plus", "Dienst", "btn btn-sm");
    actionLink(actions, m.new_machine, "plus", "Maschine anlegen", "btn btn-primary btn-sm");
    if (actions.children.length) top.appendChild(actions);

    var parts = [top];
    var up = updateFacts(m);
    if (up.length) { parts.push(section("Updates", m.updates || null)); parts.push(facts(up)); }
    if ((m.needs && m.needs.length) || (m.needed_by && m.needed_by.length)) {
      parts.push(section("Abhängigkeiten"));
      parts.push(facts([["Braucht", shortNames(m.needs)], ["Gebraucht von", shortNames(m.needed_by)]]));
    }
    parts.push(section("Dienste", m.services.length));
    if (!m.services.length) parts.push(note("Noch kein Dienst auf dieser Maschine."));
    m.services.forEach(function (s) { parts.push(serviceRow(m, s)); });
    if (m.extra.length) {
      parts.push(section("Nicht erfasste Container", m.extra.length));
      m.extra.forEach(function (s) { parts.push(containerRow(m, s)); });
    }
    render(parts);
  }

  // Update-Stand einer Maschine: Pakete (Update Dashboard) und Container (Dockhand)
  function updateFacts(m) {
    var out = [], p = m.pkg_updates, c = m.container_updates;
    if (p) {
      out.push(["Pakete", p.count ? plural(p.count, "Update", "Updates") + (p.security ? ", davon " + p.security + " sicherheitsrelevant" : "") : "aktuell"]);
      if (p.reboot) out.push(["Neustart", "nötig"]);
      out.push(["Quelle", "Update Dashboard" + (p.system ? " · " + p.system : "")]);
    }
    if (c) {
      out.push(["Container", c.count
        ? c.containers.map(function (x) { return x.name; }).join(", ")
        : "aktuell" + (c.total != null ? " (" + c.total + ")" : "")]);
      out.push([p ? "Docker" : "Quelle", "Dockhand · " + c.environment]);
    }
    return out;
  }
  function updateText(m) {
    var p = m.pkg_updates, c = m.container_updates, out = [];
    if (p && p.count) out.push(plural(p.count, "Paket", "Pakete"));
    if (c && c.count) out.push(c.count + " Container");
    if (!out.length) return (p || c) ? "aktuell" : null;
    return out.join(" · ");
  }

  function serviceRow(m, s, highlight) {
    var line = el("div", "h3d-row" + (highlight ? " is-hl" : ""));
    var main = el("button", "flex min-w-0 flex-1 cursor-pointer items-center gap-3 text-left");
    main.type = "button";
    main.addEventListener("click", function () { showService(m.key, s.id); });
    main.appendChild(toneBox("globe", STATE_TONE[s.state]));
    var text = el("span", "min-w-0 flex-1");
    text.appendChild(el("span", "block truncate text-sm font-medium", s.name));
    var meta = el("span", "mt-0.5 flex flex-wrap items-center gap-1.5 text-xs text-base-content/55");
    if (s.port) meta.appendChild(el("span", "font-mono", ":" + s.port));
    s.badges.forEach(function (b) { meta.appendChild(badge({ label: b.label, tone: b.tone, title: b.title })); });
    text.appendChild(meta);
    main.appendChild(text);
    line.appendChild(main);
    if (s.open) {
      var link = el("a", "btn btn-ghost btn-square btn-sm");
      link.href = s.open; link.target = "_blank"; link.rel = "noopener"; link.title = "Dienst in neuem Tab aufrufen";
      link.appendChild(ico("external-link", "size-4"));
      line.appendChild(link);
    }
    // Zeigen in der Liste hebt das Stockwerk am Turm hervor
    function hot(on) {
      each(towerEl[m.key].querySelectorAll(".h3d-fl, .h3d-slbl"), function (node) {
        node.classList.toggle("is-hot", on && node.dataset.sid === String(s.id));
      });
    }
    line.addEventListener("mouseenter", function () { hot(true); });
    line.addEventListener("mouseleave", function () { hot(false); });
    return line;
  }

  function showService(key, sid, animate) {
    var m = machineByKey[key];
    var s = m ? serviceOf(m, sid) : null;
    if (!s) return m ? showMachine(key, animate) : showHome(animate);
    var g = groupOf[key];
    if (s.ghost) return showGhostService(m, s, g, animate);
    select({ gid: g.id, key: key, sid: s.id }, animate);

    var top = head("globe", STATE_TONE[s.state], s.name, "Dienst auf " + m.short + (s.port ? " · Port " + s.port : ""),
      [{ label: "Heimnetz", go: function () { showHome(); } }, { label: g.label, go: function () { showGroup(g.id); } },
       { label: m.short, go: function () { showMachine(key); } }, { label: s.short }]);
    if (s.badges.length) {
      var badges = el("div", "mt-3 flex flex-wrap gap-1.5");
      s.badges.forEach(function (b) { badges.appendChild(badge(b)); });
      top.appendChild(badges);
    }
    var actions = el("div", "mt-3.5 flex flex-wrap gap-2");
    actionLink(actions, s.open, "external-link", "Aufrufen", "btn btn-primary btn-sm", true);
    actionLink(actions, "/entries/" + s.id, "pencil", "Dienst öffnen", s.open ? "btn btn-sm" : "btn btn-primary btn-sm");
    top.appendChild(actions);

    var machineLink = el("button", "link link-hover cursor-pointer text-left", m.name);
    machineLink.type = "button";
    machineLink.addEventListener("click", function () { showMachine(key); });
    var parts = [top, section("Angaben"), facts([
      ["Zustand", stateText(s.state)],
      ["Hinweis", s.reasons.join(", ")],
      ["Adresse", s.open, true],
      ["Ziel", (s.address || "") + (s.port ? ":" + s.port : ""), true],
      ["Container", s.container ? s.container.name + " · " + s.container.environment : null],
      ["Image", s.container ? s.container.image + (imageUpdate(s) ? " — Update verfügbar" : " — aktuell") : null],
      ["GitHub", s.github ? releaseLink(s.github) : null],
      ["Braucht", shortNames(s.needs)],
      ["Gebraucht von", shortNames(s.needed_by)],
      ["Maschine", machineLink],
      ["Bereich", g.label]
    ])];
    var others = m.services.filter(function (x) { return x.id !== s.id; });
    if (others.length) {
      parts.push(section("Weitere Dienste auf " + m.short, others.length));
      others.forEach(function (x) { parts.push(serviceRow(m, x)); });
    }
    render(parts);
  }
  function restore(animate) {
    if (sel.sid != null) showService(sel.key, sel.sid, animate);
    else if (sel.key) showMachine(sel.key, animate);
    else if (sel.gid) showGroup(sel.gid, animate);
    else showHome(animate);
  }

  // --- Info-Karte: Zeigen (Maus) bzw. erster Tipp (Finger) ---------------------------------
  var tipFor = null, armed = null;

  function hitId(hit) { return hit ? (hit.home ? "home" : (hit.key ? "m:" + hit.key + (hit.sid != null ? ":" + hit.sid : "") : "g:" + hit.gid)) : null; }
  function infoCard(hit, touch) {
    var box = el("div", "");
    function title(iconName, tone, text, sub) {
      var line = el("div", "flex items-start gap-2.5");
      var lead = toneBox(iconName, tone);
      line.appendChild(lead);
      var t = el("div", "min-w-0");
      t.appendChild(el("div", "text-[0.8rem] leading-snug font-semibold break-words", text));
      if (sub) t.appendChild(el("div", "text-[0.7rem] text-base-content/60 break-words", sub));
      line.appendChild(t);
      box.appendChild(line);
    }
    function lines(pairs) {
      var list = el("dl", "mt-2 grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-0.5 text-[0.72rem]");
      pairs.forEach(function (pair) {
        if (pair[1] == null || pair[1] === "") return;
        list.appendChild(el("dt", "text-base-content/55", pair[0]));
        var value = el("dd", "min-w-0 break-words text-right");
        if (pair[1].nodeType) value.appendChild(pair[1]); else value.textContent = pair[1];
        list.appendChild(value);
      });
      box.appendChild(list);
    }
    function chips(badges) {
      if (!badges.length) return;
      var wrap = el("div", "mt-2 flex flex-wrap gap-1");
      badges.forEach(function (b) { wrap.appendChild(badge({ label: b.label, tone: b.tone })); });
      box.appendChild(wrap);
    }
    function hint(text) {
      box.appendChild(el("div", "mt-2 border-t border-base-300 pt-1.5 text-[0.66rem] text-base-content/50",
        (touch ? "Nochmal tippen: " : "Klicken: ") + text));
    }
    if (hit.home) {
      var st = data.stats;
      title("house", "bg-primary/10 text-primary", "Heimnetz", plural(st.groups, "Bereich", "Bereiche"));
      lines([["Maschinen", String(st.machines)], ["Dienste", String(st.services)],
             ["Erreichbar", st.monitored ? st.online + " von " + st.monitored : null],
             ["Updates", st.updates ? st.updates + " betroffen" +
               (st.update_packages || st.update_containers ? " (" + [st.update_packages ? plural(st.update_packages, "Paket", "Pakete") : null,
                 st.update_containers ? st.update_containers + " Container" : null].filter(Boolean).join(", ") + ")" : "") : null],
             ["Handlungsbedarf", st.attention ? String(st.attention) : "keiner"]]);
      if (sel.gid) hint("ganze Karte zeigen");
      return box;
    }
    if (hit.gid) {
      var g = groupById[hit.gid];
      title(GROUP_ICON[g.kind] || "server", "bg-primary/10 text-primary", g.label, g.sub);
      var states = el("span", "inline-flex flex-wrap justify-end gap-x-2");
      ["error", "warn", "ok", "none", "off"].forEach(function (k) {
        if (!g.counts[k]) return;
        var one = el("span", "inline-flex items-center gap-1");
        one.appendChild(dot(k));
        one.appendChild(document.createTextNode(g.counts[k] + " " + STATE_TEXT[k]));
        states.appendChild(one);
      });
      lines([["Maschinen", String(g.machines.length)], ["Dienste", String(g.services)], ["Zustand", g.fresh ? null : states],
             ["Nicht erfasst", g.ghosts.length ? String(g.ghosts.length) : null]]);
      if (sel.gid !== g.id || sel.key) hint("Bereich heranholen");
      return box;
    }
    var m = machineByKey[hit.key], grp = groupOf[hit.key];
    var s = hit.sid != null ? serviceOf(m, hit.sid) : null;
    if (s && s.ghost) {
      title("container", GHOST_TONE, s.name, "Container auf " + m.short + " · nicht erfasst");
      lines([["Image", s.image], ["Port", s.port ? String(s.port) : "keiner veröffentlicht"], ["Zustand", s.status], ["Quelle", s.source]]);
      if (String(sel.sid) !== String(s.id)) hint("Einzelheiten und Hinzufügen");
      return box;
    }
    if (m.ghost) {
      title(KIND_ICON[m.kind] || "box", GHOST_TONE, m.name, m.kind_label + " · nicht erfasst");
      lines([["Adresse", m.address], ["Zustand", m.status], ["Quelle", m.source], ["Bereich", grp.label],
             ["Container", m.extra.length ? String(m.extra.length) : null]]);
      if (sel.key !== m.key) hint("Einzelheiten und Hinzufügen");
      return box;
    }
    if (s) {
      title("globe", STATE_TONE[s.state], s.name, "Dienst auf " + m.short);
      lines([["Zustand", stateText(s.state)], ["Hinweis", s.reasons.join(", ")], ["Port", s.port ? String(s.port) : null],
             ["Ziel", s.address], ["Adresse", s.open],
             ["Image", s.container ? (imageUpdate(s) ? "Update verfügbar" : "aktuell") : null],
             ["GitHub", s.github ? releaseText(s.github) : null]]);
      chips(s.badges);
      if (String(sel.sid) !== String(s.id)) hint("Einzelheiten zum Dienst");
      return box;
    }
    title(KIND_ICON[m.kind] || "server", m.kind === "node" ? "bg-primary/10 text-primary" : "bg-base-200 text-base-content/70",
      m.name, m.kind_label);
    var names = m.services.slice(0, 4).map(function (x) { return x.short; }).join(", ") +
      (m.services.length > 4 ? " + " + (m.services.length - 4) : "");
    lines([["Zustand", stateText(m.worst)], ["Hinweis", m.reasons.join(", ")], ["Adresse", m.address], ["Bereich", grp.label],
           ["Updates", updateText(m)],
           ["Dienste", m.services.length ? m.services.length + " — " + names : "keine"],
           ["Nicht erfasst", m.extra.length ? m.extra.length + " Container" : null], ["Notiz", m.note]]);
    chips(m.badges);
    if (sel.key !== m.key) hint(m.services.length ? "Maschine öffnen, Dienste zeigen" : "Maschine heranholen");
    return box;
  }
  function showTip(hit, clientX, clientY, touch) {
    var id = hitId(hit);
    if (tipFor !== id) {
      tip.textContent = "";
      tip.appendChild(infoCard(hit, touch));
      tipFor = id;
    }
    tip.hidden = false;
    var box = stage.getBoundingClientRect();
    var x = clientX - box.left + 16, y = clientY - box.top + 16;
    if (x + tip.offsetWidth > box.width - 8) x = clientX - box.left - tip.offsetWidth - 14;
    tip.style.left = clamp(x, 8, Math.max(8, box.width - tip.offsetWidth - 8)) + "px";
    tip.style.top = clamp(y, 8, Math.max(8, box.height - tip.offsetHeight - 8)) + "px";
  }
  function hideTip() { tip.hidden = true; tipFor = null; }

  // --- Suche ----------------------------------------------------------------------
  function runSearch() {
    var q = search.value.trim().toLowerCase();
    world.classList.toggle("has-filter", !!q);
    if (!q) {
      Object.keys(towerEl).forEach(function (k) { towerEl[k].classList.remove("is-dim"); });
      restore(false);
      return [];
    }
    if (sel.gid) select({ gid: null, key: null, sid: null }, true);   // Suche geht immer über die ganze Karte
    var hits = [];
    groups.forEach(function (g) {
      g.items.forEach(function (m) {
        var own = (m.name + " " + (m.address || "")).toLowerCase().indexOf(q) >= 0;
        var services = m.floors.filter(function (s) { return (s.name + " " + (s.port || "")).toLowerCase().indexOf(q) >= 0; });
        towerEl[m.key].classList.toggle("is-dim", !own && !services.length);
        if (own) hits.push({ m: m, s: null });
        services.forEach(function (s) { hits.push({ m: m, s: s }); });
      });
    });
    var parts = [head("list", "bg-primary/10 text-primary", "Suche", plural(hits.length, "Treffer", "Treffer") + " für „" + search.value.trim() + "“",
      [{ label: "Heimnetz", go: clearSearch }, { label: "Suche" }])];
    if (!hits.length) parts.push(note("Nichts gefunden."));
    hits.slice(0, 40).forEach(function (h) {
      parts.push(row({
        lead: toneBox(h.s ? (h.s.ghost ? "container" : "globe") : (KIND_ICON[h.m.kind] || "server"),
          (h.s || h.m).ghost ? GHOST_TONE : "bg-base-200 text-base-content/70"),
        title: h.s ? h.s.name : h.m.name,
        sub: ((h.s || h.m).ghost ? "nicht erfasst · " : "") +
          (h.s ? (h.s.ghost ? "Container" : "Dienst") + " auf " + h.m.short : h.m.kind_label + (h.m.address ? " · " + h.m.address : "")),
        go: function () { pickHit(h); }
      }));
    });
    render(parts);
    return hits;
  }
  function clearSearch() {
    search.value = "";
    world.classList.remove("has-filter");
    Object.keys(towerEl).forEach(function (k) { towerEl[k].classList.remove("is-dim"); });
  }
  function pickHit(h) { clearSearch(); open(h.m.key, h.s ? h.s.id : null); }
  search.addEventListener("input", runSearch);
  search.addEventListener("keydown", function (e) {
    if (e.key === "Enter") {
      var hits = runSearch();
      if (hits.length) pickHit(hits[0]);
    } else if (e.key === "Escape") {
      clearSearch(); restore(false);
    }
    e.stopPropagation();
  });

  // --- Zeiger: drehen, verschieben, zoomen, anklicken -----------------------------------
  var pointers = {}, drag = null, pinch = null;

  function inOverlay(target) { return !!(target.closest && target.closest(".h3d-overlay")); }
  function pick(target) {
    if (!target || !target.closest || !world.contains(target)) return null;
    var part = target.closest(".h3d-fl, .h3d-slbl"), tw = target.closest(".h3d-tw"), plat = target.closest(".h3d-plat");
    if (tw) return { key: tw.dataset.key, sid: part && part.dataset.sid ? part.dataset.sid : null };
    if (plat) return { gid: plat.dataset.gid };
    if (target.closest(".h3d-core")) return { home: true };
    return null;
  }
  function act(hit) {
    if (hit.home) showHome();
    else if (hit.key && hit.sid != null) showService(hit.key, hit.sid);
    else if (hit.key) { if (sel.key !== hit.key || sel.sid != null) showMachine(hit.key); }
    else showGroup(hit.gid);
  }
  stage.addEventListener("pointerdown", function (e) {
    if (inOverlay(e.target) || (e.pointerType === "mouse" && e.button > 2)) return;
    pointers[e.pointerId] = { x: e.clientX, y: e.clientY };
    var ids = Object.keys(pointers);
    if (ids.length === 2) {
      var a = pointers[ids[0]], b = pointers[ids[1]];
      pinch = { dist: Math.hypot(a.x - b.x, a.y - b.y), zoom: cam.zoom };
      drag = null;
      return;
    }
    drag = { x: e.clientX, y: e.clientY, moved: false, target: e.target,
             pan: e.shiftKey || e.button === 1 || e.button === 2 };
    if (e.pointerType === "mouse") hideTip();
  });
  window.addEventListener("pointermove", function (e) {
    if (!pointers[e.pointerId]) return;
    pointers[e.pointerId] = { x: e.clientX, y: e.clientY };
    if (pinch) {
      var ids = Object.keys(pointers);
      if (ids.length < 2) return;
      var a = pointers[ids[0]], b = pointers[ids[1]];
      moving();
      moveTo({ zoom: clamp(pinch.zoom * Math.hypot(a.x - b.x, a.y - b.y) / pinch.dist, 0.2, 2.8) }, false);
      return;
    }
    if (!drag) return;
    var dx = e.clientX - drag.x, dy = e.clientY - drag.y;
    if (!drag.moved && Math.hypot(dx, dy) < 6) return;
    drag.moved = true;
    armed = null;
    hideTip();
    stage.classList.add("is-drag");
    drag.x = e.clientX; drag.y = e.clientY;
    moving();
    if (drag.pan) {
      // Bildschirm → Welt: Zoom, Neigung und Drehung zurücknehmen
      var rad = -cam.yaw * Math.PI / 180;
      var sx = dx / cam.zoom, sy = dy / (cam.zoom * Math.cos(cam.pitch * Math.PI / 180));
      moveTo({ tx: cam.tx - (sx * Math.cos(rad) - sy * Math.sin(rad)), ty: cam.ty - (sx * Math.sin(rad) + sy * Math.cos(rad)) }, false);
    } else {
      moveTo({ yaw: cam.yaw + dx * 0.35, pitch: clamp(cam.pitch - dy * 0.25, 18, 82) }, false);
    }
  });
  function release(e) {
    if (!pointers[e.pointerId]) return;
    delete pointers[e.pointerId];
    if (pinch) { if (Object.keys(pointers).length < 2) pinch = null; return; }
    var d = drag;
    drag = null;
    stage.classList.remove("is-drag");
    if (!d) return;
    if (d.moved) { saveAngles(); return; }
    if (e.type !== "pointerup" || e.button !== 0) return;
    var hit = pick(d.target);
    if (e.pointerType !== "mouse") {
      // Finger: erst die Info-Karte, mit dem zweiten Tipp auf dasselbe hineinfahren
      var id = hitId(hit);
      if (!hit) { armed = null; hideTip(); return; }
      if (armed !== id) { armed = id; tipFor = null; showTip(hit, e.clientX, e.clientY, true); return; }
    }
    if (hit) act(hit);
  }
  window.addEventListener("pointerup", release);
  window.addEventListener("pointercancel", release);
  stage.addEventListener("contextmenu", function (e) { if (!inOverlay(e.target)) e.preventDefault(); });
  stage.addEventListener("wheel", function (e) {
    if (inOverlay(e.target)) return;
    e.preventDefault();
    moving();
    moveTo({ zoom: clamp(cam.zoom * Math.exp(-e.deltaY * 0.0012), 0.2, 2.8) }, false);
  }, { passive: false });
  stage.addEventListener("pointermove", function (e) {
    if (e.pointerType !== "mouse") return;
    if ((drag && drag.moved) || inOverlay(e.target)) return hideTip();
    var hit = pick(e.target);
    if (!hit) return hideTip();
    showTip(hit, e.clientX, e.clientY, false);
  });
  stage.addEventListener("pointerleave", function (e) { if (e.pointerType === "mouse") hideTip(); });

  // --- Knöpfe, Tastatur, Größe ------------------------------------------------------
  root.querySelector(".h3d-tools").addEventListener("click", function (e) {
    var btn = e.target.closest("[data-act]");
    if (!btn) return;
    var act = btn.dataset.act;
    if (act === "zoom-in") moveTo({ zoom: clamp(cam.zoom * 1.3, 0.2, 2.8) }, true);
    else if (act === "zoom-out") moveTo({ zoom: clamp(cam.zoom / 1.3, 0.2, 2.8) }, true);
    else if (act === "reset") {
      clearSearch();
      cam.yaw = ((cam.yaw + 180) % 360 + 360) % 360 - 180;   // kürzester Weg zurück
      apply();
      requestAnimationFrame(function () { moveTo({ yaw: DEFAULT_YAW, pitch: DEFAULT_PITCH }, true); showHome(); saveAngles(); });
    } else if (act === "attn") {
      var only = world.classList.toggle("only-attn");
      btn.setAttribute("aria-pressed", only ? "true" : "false");
      btn.classList.toggle("btn-active", only);
      try { localStorage.setItem("h3d-attn", only ? "1" : "0"); } catch (err) { /* ohne Speicher */ }
    } else if (act === "labels") {
      var off = world.classList.toggle("no-labels");
      btn.setAttribute("aria-pressed", off ? "false" : "true");
      try { localStorage.setItem("h3d-labels", off ? "0" : "1"); } catch (err) { /* ohne Speicher */ }
    } else if (act === "ghosts") {
      // andere Anordnung (Plattformen wachsen und schrumpfen): die Karte wird neu gebaut
      try { localStorage.setItem("h3d-ghosts", showGhosts ? "0" : "1"); } catch (err) { /* ohne Speicher */ }
      location.reload();
    } else if (act === "full") {
      if (document.fullscreenElement) document.exitFullscreen();
      else if (root.requestFullscreen) root.requestFullscreen();
    }
  });
  document.addEventListener("keydown", function (e) {
    if (e.key !== "Escape" || /INPUT|TEXTAREA|SELECT/.test((e.target.tagName || ""))) return;
    goBack();
  });
  var resizeTimer = null;
  function refit() {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(function () { moveTo(currentView(), false); }, 120);
  }
  if (window.ResizeObserver) new ResizeObserver(refit).observe(stage); else window.addEventListener("resize", refit);

  // --- Start: gespeicherte Blickrichtung, Auswahl aus der Adresse ---------------------------
  try {
    var saved = JSON.parse(localStorage.getItem("h3d-cam") || "null");
    if (saved && isFinite(saved.yaw) && isFinite(saved.pitch)) { cam.yaw = saved.yaw; cam.pitch = clamp(saved.pitch, 18, 82); }
    if (localStorage.getItem("h3d-attn") === "1") {
      world.classList.add("only-attn");
      var attnBtn = root.querySelector('[data-act="attn"]');
      if (attnBtn) { attnBtn.setAttribute("aria-pressed", "true"); attnBtn.classList.add("btn-active"); }
    }
    if (localStorage.getItem("h3d-labels") === "0") {
      world.classList.add("no-labels");
      root.querySelector('[data-act="labels"]').setAttribute("aria-pressed", "false");
    }
  } catch (e) { /* ohne Speicher */ }

  var ghostBtn = root.querySelector('[data-act="ghosts"]');
  if (ghostBtn) ghostBtn.setAttribute("aria-pressed", showGhosts ? "true" : "false");
  root.classList.toggle("no-ghosts", !showGhosts);
  // Die erste Suche läuft noch (gleich nach dem Start)? Nachsehen und die Karte neu laden, sobald sie fertig ist.
  if (found.configured && found.loaded === false && window.fetch) {
    var tries = 0;
    var waiting = setInterval(function () {
      if (++tries > 30) return clearInterval(waiting);
      fetch(hub("/discover/status"), { credentials: "same-origin" })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (st) { if (st && st.loaded) { clearInterval(waiting); location.reload(); } })
        .catch(function () { /* nächster Versuch */ });
    }, 3000);
  }

  var params = {};
  location.hash.replace(/^#/, "").split("&").forEach(function (part) {
    var kv = part.split("=");
    if (kv[0]) params[kv[0]] = decodeURIComponent(kv[1] || "");
  });
  if (params.m && machineByKey[params.m]) {
    open(params.m, params.s || null);
    moveTo(currentView(), false);
  } else if (params.g && groupById[params.g]) {
    showGroup(params.g, false);
  } else {
    // kleiner Kameraschwenk zur Begrüßung
    var endYaw = cam.yaw;
    showHome(false);
    var end = homeView();
    moveTo({ yaw: endYaw + 22, zoom: end.zoom * 0.86 }, false);
    requestAnimationFrame(function () {
      requestAnimationFrame(function () { moveTo({ yaw: endYaw, zoom: end.zoom }, true); });
    });
  }
})();
