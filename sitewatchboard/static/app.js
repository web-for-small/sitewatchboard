// Small helpers. Every page also works without JavaScript.
(function () {
  "use strict";
  // show only the part of a form that belongs to the chosen option
  document.querySelectorAll("[data-show]").forEach(function (part) {
    var rule = part.dataset.show.split("="), inputs = document.querySelectorAll('[name="' + rule[0] + '"]');
    function update() {
      var chosen = document.querySelector('[name="' + rule[0] + '"]:checked');
      part.hidden = !chosen || chosen.value !== rule[1];
    }
    inputs.forEach(function (i) { i.addEventListener("change", update); });
    update();
  });
  // suggest the time zone of this browser on the first page
  var zone = document.querySelector('[data-guess-zone="1"]');
  if (zone) {
    try {
      var guess = Intl.DateTimeFormat().resolvedOptions().timeZone;
      if (Array.from(zone.options).some(function (o) { return o.value === guess; })) { zone.value = guess; }
    } catch (e) { /* keep UTC */ }
  }
  // a link to a website row opens that row
  function openTarget() {
    var row = location.hash && document.getElementById(location.hash.slice(1));
    if (!row) { return; }
    var folds = [row.querySelector("details.fold")], up = row;
    while ((up = up.parentElement)) { if (up.tagName === "DETAILS") { folds.push(up); } }
    folds.forEach(function (d) { if (d) { d.open = true; } });
    if (row.tagName === "DETAILS") { row.open = true; }
    row.scrollIntoView();
  }
  window.addEventListener("hashchange", openTarget);
  openTarget();
  document.querySelectorAll('.att a[href^="#"]').forEach(function (a) { a.addEventListener("click", function () { setTimeout(openTarget, 0); }); });
  // remember which groups are folded; the server reads this cookie, so the page does not jump
  document.querySelectorAll("details.fold > summary").forEach(function (s) {
    s.addEventListener("click", function (e) {
      if (e.target.closest("a, button")) { return; }
      // the browser opens or closes it right after this click, so this one counts the other way round
      var closed = Array.from(document.querySelectorAll("details.fold")).filter(function (d) { return d === s.parentElement ? d.open : !d.open; }).map(function (d) { return d.dataset.fold; });
      document.cookie = "folded=" + closed.join(".") + "; path=/; max-age=31536000; samesite=lax" + (location.protocol === "https:" ? "; secure" : "");
    });
  });
  // the menu on phones closes with Escape or a tap next to it
  var menu = document.getElementById("menu");
  if (menu) {
    document.addEventListener("keydown", function (e) { if (e.key === "Escape") { menu.checked = false; } });
    document.addEventListener("click", function (e) {
      if (menu.checked && !e.target.closest("header")) { menu.checked = false; e.preventDefault(); e.stopPropagation(); }   // only close: do not press what is underneath
    }, true);
  }
  // keep the page fresh, but never while somebody is reading an open row
  var seconds = Number(document.body.dataset.refresh || 0);
  if (seconds) {
    setInterval(function () {
      if (!document.hidden && !document.querySelector("details.fold[open] details.row[open], .menu:checked")) {
        if (location.hash) { history.replaceState(null, "", location.pathname + location.search); }
        location.reload();
      }
    }, seconds * 1000);
  }
  // one click is enough
  document.querySelectorAll("form").forEach(function (f) {
    f.addEventListener("submit", function (e) {
      if (f.dataset.sent) { e.preventDefault(); return; }
      if ((f.getAttribute("action") || "").indexOf("/export") < 0) { f.dataset.sent = "1"; }
    });
  });
  window.addEventListener("pageshow", function () { document.querySelectorAll("form").forEach(function (f) { delete f.dataset.sent; }); });
})();
