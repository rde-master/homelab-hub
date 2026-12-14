/* Generische Sortierung und Schnellfilter für Tabellen. Kein Framework —
 * reines Vanilla-JS, wirkt auf jede <table class="sortable"> bzw. jedes
 * Eingabefeld mit [data-table-filter="<CSS-Selektor>"].
 */
(function () {
  function rowSearchText(row) {
    var parts = [row.textContent];
    row.querySelectorAll("input, select, textarea").forEach(function (el) {
      if (el.tagName === "SELECT") {
        var opt = el.options[el.selectedIndex];
        if (opt) parts.push(opt.textContent);
      } else {
        parts.push(el.value || "");
      }
    });
    return parts.join(" ").toLowerCase();
  }

  function cellValue(row, index) {
    var cell = row.children[index];
    if (!cell) return "";
    if (cell.hasAttribute("data-sort-value")) return cell.getAttribute("data-sort-value");
    var input = cell.querySelector("input, select");
    if (input) return input.value || "";
    return cell.textContent.trim();
  }

  function compareValues(a, b) {
    var an = parseFloat(a.replace(",", "."));
    var bn = parseFloat(b.replace(",", "."));
    var numeric = a !== "" && b !== "" && !isNaN(an) && !isNaN(bn) &&
      /^-?[0-9.,]+$/.test(a) && /^-?[0-9.,]+$/.test(b);
    if (numeric) return an - bn;
    return a.localeCompare(b, "de", { sensitivity: "base", numeric: true });
  }

  function sortTable(table, columnIndex, dir) {
    var tbody = table.tBodies[0];
    if (!tbody) return;
    var rows = Array.prototype.slice.call(tbody.rows).filter(function (r) {
      return !r.classList.contains("no-match-row");
    });
    rows.sort(function (r1, r2) {
      var cmp = compareValues(cellValue(r1, columnIndex), cellValue(r2, columnIndex));
      return dir === "asc" ? cmp : -cmp;
    });
    rows.forEach(function (r) { tbody.appendChild(r); });
  }

  function initSortableTables() {
    document.querySelectorAll("table.sortable").forEach(function (table) {
      var headers = table.querySelectorAll("thead th");
      headers.forEach(function (th, index) {
        if (th.hasAttribute("data-no-sort")) return;
        th.classList.add("sortable-header");
        th.setAttribute("aria-sort", "none");
        var indicator = document.createElement("span");
        indicator.className = "sort-indicator";
        indicator.innerHTML = '<span class="caret caret-up"></span><span class="caret caret-down"></span>';
        th.appendChild(indicator);
        th.addEventListener("click", function () {
          var dir = th.getAttribute("data-sort-dir") === "asc" ? "desc" : "asc";
          headers.forEach(function (h) {
            h.removeAttribute("data-sort-dir");
            h.classList.remove("sort-asc", "sort-desc");
            h.setAttribute("aria-sort", "none");
          });
          th.setAttribute("data-sort-dir", dir);
          th.classList.add(dir === "asc" ? "sort-asc" : "sort-desc");
          th.setAttribute("aria-sort", dir === "asc" ? "ascending" : "descending");
          sortTable(table, index, dir);
        });
      });
    });
  }

  function initFilterableTables() {
    document.querySelectorAll("[data-table-filter]").forEach(function (input) {
      var tables = document.querySelectorAll(input.getAttribute("data-table-filter"));
      input.addEventListener("input", function () {
        var q = input.value.trim().toLowerCase();
        tables.forEach(function (table) {
          var tbody = table.tBodies[0];
          if (!tbody) return;
          var visible = 0;
          Array.prototype.slice.call(tbody.rows).forEach(function (row) {
            if (row.classList.contains("no-match-row")) return;
            var match = q === "" || rowSearchText(row).indexOf(q) !== -1;
            row.style.display = match ? "" : "none";
            if (match) visible++;
          });
          var noMatchRow = tbody.querySelector("tr.no-match-row");
          if (visible === 0 && q !== "") {
            if (!noMatchRow) {
              noMatchRow = document.createElement("tr");
              noMatchRow.className = "no-match-row";
              var td = document.createElement("td");
              td.colSpan = table.querySelectorAll("thead th").length || 1;
              td.className = "empty-row";
              td.textContent = "Keine Treffer.";
              noMatchRow.appendChild(td);
              tbody.appendChild(noMatchRow);
            }
            noMatchRow.style.display = "";
          } else if (noMatchRow) {
            noMatchRow.style.display = "none";
          }
        });
      });
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    initSortableTables();
    initFilterableTables();
  });
})();
