/* Container-Assistent (/lxc/new): Knoten-Daten nachladen, Profile und Netzdaten
   einsetzen, Abhängigkeiten der Schritte und die Zusammenfassung. */
(function () {
  "use strict";
  var form = document.getElementById("lxc-form");
  if (!form) return;
  var $ = function (sel) { return form.querySelector(sel); };
  var $$ = function (sel) { return Array.prototype.slice.call(form.querySelectorAll(sel)); };
  var field = function (name) { return form.elements[name]; };
  var target = $("#lxc-target"), templateSel = $("#lxc-template"), storageSel = $("#lxc-storage"), bridgeSel = $("#lxc-bridge");
  var wanted = {template: form.dataset.template, storage: form.dataset.storage, bridge: form.dataset.bridge || "vmbr0"};

  function option(value, text, selected, disabled) {
    var o = document.createElement("option");
    o.value = value; o.textContent = text; o.selected = !!selected; o.disabled = !!disabled;
    return o;
  }
  function gb(bytes) { return bytes ? (bytes / 1073741824).toFixed(bytes > 1e11 ? 0 : 1) + " GB" : "?"; }
  function slug(text) {
    return (text || "").toLowerCase().normalize("NFKD").replace(/[\u0300-\u036f]/g, "")
      .replace(/ä/g, "ae").replace(/ö/g, "oe").replace(/ü/g, "ue").replace(/ß/g, "ss")
      .replace(/[^a-z0-9-]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 63);
  }

  // --- Knoten: Templates, Storages, Bridges, VM-ID, Rechte ---
  function loadNode() {
    var parts = (target.value || "").split("|");
    field("source_id").value = parts[0] || "";
    field("node").value = parts[1] || "";
    var errorBox = $("[data-options-error]"), missing = $("[data-missing]");
    errorBox.classList.add("hidden"); missing.classList.add("hidden");
    if (!parts[1]) { summary(); return; }
    templateSel.replaceChildren(option("", "lädt …")); storageSel.replaceChildren(option("", "lädt …"));
    var url = form.dataset.optionsUrl + "?source_id=" + encodeURIComponent(parts[0]) + "&node=" + encodeURIComponent(parts[1]);
    fetch(url, {credentials: "same-origin"}).then(function (r) { return r.json(); }).then(function (data) {
      if (data.error) throw new Error(data.error);
      templateSel.replaceChildren(option("", data.templates.length ? "— wählen —" : "kein Template auf diesem Knoten"));
      data.templates.forEach(function (t) {
        templateSel.appendChild(option(t.volid, t.name.replace(/\.tar\.(zst|gz|xz)$/, "") + " (" + t.storage + ")", t.volid === wanted.template));
      });
      if (!wanted.template && data.templates.length === 1) templateSel.selectedIndex = 1;
      storageSel.replaceChildren();
      data.storages.forEach(function (s, i) {
        var text = s.id + " · " + gb(s.avail) + " frei" + (s.allowed === false ? " · keine Rechte" : "");
        storageSel.appendChild(option(s.id, text, wanted.storage ? s.id === wanted.storage : i === 0, s.allowed === false));
      });
      if (!data.storages.length) storageSel.appendChild(option("", "kein Storage für Container"));
      bridgeSel.replaceChildren();
      (data.bridges.length ? data.bridges : ["vmbr0"]).forEach(function (b) { bridgeSel.appendChild(option(b, b, b === wanted.bridge)); });
      $("#lxc-vmid").placeholder = data.vmid;
      $("[data-vmid]").textContent = data.vmid;
      if (data.missing.length) {
        $("[data-missing-list]").textContent = data.missing.join(", ");
        var box = $("[data-commands]"); box.replaceChildren();
        data.commands.forEach(function (c) {
          var wrap = document.createElement("div");
          var label = document.createElement("div"); label.className = "text-xs font-semibold"; label.textContent = c.label + " — " + c.note;
          var pre = document.createElement("pre"); pre.className = "mt-1 overflow-x-auto rounded bg-base-100 p-2 font-mono text-xs"; pre.textContent = c.command;
          wrap.append(label, pre); box.appendChild(wrap);
        });
        missing.classList.remove("hidden");
      }
      summary();
    }).catch(function (err) {
      errorBox.textContent = "Knoten nicht abrufbar: " + err.message;
      errorBox.classList.remove("hidden");
      templateSel.replaceChildren(option("", "—")); storageSel.replaceChildren(option("", "—"));
    });
  }

  // --- Profile ---
  $$("[data-profile]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      ["cores", "memory", "swap", "disk"].forEach(function (k) { field(k).value = btn.dataset[k]; });
      $$("[data-profile]").forEach(function (b) { b.classList.toggle("btn-primary", b === btn); b.classList.toggle("btn-active", b === btn); });
      summary();
    });
  });
  function markProfile() {
    $$("[data-profile]").forEach(function (b) {
      var on = ["cores", "memory", "swap", "disk"].every(function (k) { return String(field(k).value) === b.dataset[k]; });
      b.classList.toggle("btn-primary", on); b.classList.toggle("btn-active", on);
    });
  }

  // --- Netzwerk ---
  function chosenIp() {
    var r = $("input[name=ip]:checked");
    if (!r) return "";
    if (r.hasAttribute("data-manual")) return $("#lxc-ip-manual").value.trim();
    return r.value;
  }
  $$("input[name=ip]").forEach(function (r) {
    r.addEventListener("change", function () {
      field("planned_id").value = r.dataset.planned || "";
      if (r.dataset.prefix !== undefined && !r.hasAttribute("data-manual")) {
        field("prefix").value = r.dataset.prefix || ""; field("gateway").value = r.dataset.gateway || ""; field("vlan").value = r.dataset.vlan || "";
      }
      var host = $("#lxc-hostname");
      if (r.dataset.label && !host.value) { host.value = slug(r.dataset.label); }
      $$(".lxc-ip").forEach(function (l) { l.classList.toggle("ring-2", l.contains(r) && r.checked); l.classList.toggle("ring-primary/40", l.contains(r) && r.checked); });
      summary();
    });
  });
  $("#lxc-ip-manual").addEventListener("input", function () {
    var manual = $("input[name=ip][data-manual]"); manual.checked = true; field("planned_id").value = ""; summary();
  });

  // --- Schritte danach: Abhängigkeiten ---
  function after() {
    var docker = field("after_docker"), kuma = field("after_kuma"), ssh = field("after_ssh"), entry = field("after_entry");
    if (docker.checked) { ssh.checked = true; }
    if (docker.checked || kuma.checked || ssh.checked) { entry.checked = true; }
    $$("[data-for]").forEach(function (sel) { sel.classList.toggle("hidden", !field(sel.dataset.for).checked); });
    var cred = $("#lxc-credential"), kind = cred.selectedOptions[0] && cred.selectedOptions[0].dataset.kind;
    $("[data-node-credential]").classList.toggle("hidden", !(ssh.checked && kind && kind !== "ssh_key"));
  }
  $$("[data-after] input[type=checkbox]").forEach(function (c) { c.addEventListener("change", function () { after(); summary(); }); });
  $("#lxc-credential").addEventListener("change", after);

  // --- Zusammenfassung ---
  function setSum(key, text) { var el = $("[data-sum=" + key + "]"); if (el) el.textContent = text || "—"; }
  function summary() {
    var host = $("#lxc-hostname").value.trim().toLowerCase(), full = $("[data-fullname]");
    var name = host ? (full.dataset.prefix || "") + host + (full.dataset.zone ? "." + full.dataset.zone.replace(/^\.|\.$/g, "") : "") : "";
    full.textContent = name || "—";
    setSum("target", target.value ? target.selectedOptions[0].textContent + (field("vmid").value ? " · " + field("vmid").value : "") : "");
    setSum("hostname", name);
    setSum("template", templateSel.value ? templateSel.selectedOptions[0].textContent : "");
    var mem = Number(field("memory").value);
    setSum("resources", field("cores").value + " Kern(e) · " + (mem >= 1024 ? (mem / 1024).toFixed(mem % 1024 ? 1 : 0) + " GB" : mem + " MB") +
      " RAM · " + field("disk").value + " GB" + (storageSel.value ? " auf " + storageSel.value : ""));
    var ip = chosenIp(), planned = $("input[name=ip]:checked");
    setSum("ip", ip === "dhcp" ? "DHCP" : ip ? ip + (field("prefix").value ? "/" + field("prefix").value : "") +
      (field("vlan").value ? " · VLAN " + field("vlan").value : "") + (planned && planned.dataset.label ? " · vorgemerkt" : "") : "");
    var steps = [];
    if (field("after_entry").checked) steps.push("Eintrag");
    if (field("after_ssh").checked) steps.push("SSH");
    if (field("after_docker").checked) steps.push("Docker + Dockhand");
    if (field("after_kuma").checked) steps.push("Monitor");
    setSum("after", steps.join(" · ") || "nur anlegen");
    markProfile();
  }

  target.addEventListener("change", loadNode);
  form.addEventListener("input", summary);
  form.addEventListener("change", summary);
  form.addEventListener("submit", function () {
    var manual = $("input[name=ip][data-manual]");
    if (manual && manual.checked) manual.value = $("#lxc-ip-manual").value.trim();
  });
  after();
  var preset = $("input[name=ip]:checked");
  if (preset) preset.dispatchEvent(new Event("change"));
  if (target.value) loadNode(); else summary();
})();
