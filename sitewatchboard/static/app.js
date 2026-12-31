// Small helpers. Every page also works without JavaScript.
(function () {
  "use strict";
  // everything that belongs to the content of a page; runs again when the content is replaced
  function prepare(root) {
    // show only the part of a form that belongs to the chosen option
    root.querySelectorAll("[data-show]").forEach(function (part) {
      var rule = part.dataset.show.split("="), inputs = document.querySelectorAll('[name="' + rule[0] + '"]');
      function update() {
        var chosen = document.querySelector('[name="' + rule[0] + '"]:checked') || document.querySelector('select[name="' + rule[0] + '"]');
        part.hidden = !chosen || chosen.value !== rule[1];
      }
      inputs.forEach(function (i) { i.addEventListener("change", update); });
      update();
    });
    root.querySelectorAll('.att a[href^="#"]').forEach(function (a) { a.addEventListener("click", function () { setTimeout(openTarget, 0); }); });
    // remember which groups are folded; the server reads this cookie, so the page does not jump
    root.querySelectorAll("details.fold > summary").forEach(function (s) {
      s.addEventListener("click", function (e) {
        if (e.target.closest("a, button")) { return; }
        // the browser opens or closes it right after this click, so this one counts the other way round
        var closed = Array.from(document.querySelectorAll("details.fold")).filter(function (d) { return d === s.parentElement ? d.open : !d.open; }).map(function (d) { return d.dataset.fold; });
        // what is folded on other pages stays folded
        var here = Array.from(document.querySelectorAll("details.fold")).map(function (d) { return d.dataset.fold; });
        var before = (document.cookie.match(/(?:^|; )folded=([^;]*)/) || ["", ""])[1].split(".");
        closed = closed.concat(before.filter(function (k) { return k && here.indexOf(k) < 0; }));
        document.cookie = "folded=" + closed.join(".") + "; path=/; max-age=31536000; samesite=lax" + (location.protocol === "https:" ? "; secure" : "");
      });
    });
    // the print button only makes sense with JavaScript
    root.querySelectorAll("[data-print]").forEach(function (b) { b.hidden = false; b.addEventListener("click", function () { window.print(); }); });
    // one click is enough
    root.querySelectorAll("form").forEach(function (f) {
      f.addEventListener("submit", function (e) {
        if (f.dataset.sent) { e.preventDefault(); return; }
        if ((f.getAttribute("action") || "").indexOf("/export") < 0) { f.dataset.sent = "1"; }
        if (/\/acknowledge$/.test(f.getAttribute("action") || "") && every()) { e.preventDefault(); acknowledge(f); }
      });
    });
  }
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
  // what is inside a website row comes from the server when the row is opened
  function load(row) {
    var box = row.querySelector(".inside");
    if (!box || box.dataset.busy) { return; }
    box.dataset.busy = "1";
    fetch(box.dataset.load, { cache: "no-store" }).then(function (r) {
      if (r.redirected) { location.reload(); }          // logged out
      if (!r.ok || r.redirected) { throw new Error(r.status); }
      return r.text();
    }).then(function (text) {
      if (!box.isConnected || box.querySelector("form[data-sent]")) { return; }
      box.replaceChildren.apply(box, Array.from(new DOMParser().parseFromString(text, "text/html").body.childNodes));
      box.dataset.full = "1";
      prepare(box);
    }).catch(function () { /* the link to the full page stays, or the last details */ }).finally(function () { delete box.dataset.busy; });
  }
  // "toggle" does not bubble, so listen on the way down
  document.addEventListener("toggle", function (e) { if (e.target.matches("details.row[open]") && !e.target.querySelector(".inside[data-full]")) { load(e.target); } }, true);
  prepare(document);
  window.addEventListener("hashchange", openTarget);
  openTarget();
  // the menu on phones closes with Escape or a tap next to it
  var menu = document.getElementById("menu");
  if (menu) {
    document.addEventListener("keydown", function (e) { if (e.key === "Escape") { menu.checked = false; } });
    document.addEventListener("click", function (e) {
      if (menu.checked && !e.target.closest("header")) { menu.checked = false; e.preventDefault(); e.stopPropagation(); }   // only close: do not press what is underneath
    }, true);
  }
  // keep the page fresh: only the content is replaced, so open rows stay open and nothing jumps
  var last = Date.now(), loading = false, turn = 0, queue = Promise.resolve();
  function every() { return 1000 * Number(document.body.dataset.refresh || 0); }
  // calls back with every part that can be opened and a name that stays the same when other parts come and go
  function parts(root, each) {
    var count = {};
    root.querySelectorAll("details").forEach(function (d) {
      var k = d.id || d.dataset.fold || (d.closest("[id]") ? d.closest("[id]").id : "") + "/" + d.className;
      count[k] = (count[k] || 0) + 1;
      each(d, k + "/" + count[k]);
    });
  }
  function swap(text) {
    var fresh = new DOMParser().parseFromString(text, "text/html"), open = {}, now = document.querySelector("main"), next = fresh.querySelector("main");
    if (!next || !fresh.body.dataset.refresh) { location.reload(); return; }          // logged out, or something else
    parts(now, function (d, k) { open[k] = d.open; });
    parts(next, function (d, k) { if (k in open) { d.open = open[k]; } });
    var row = now.querySelector("details.row[open]"), before = row && row.getBoundingClientRect().top;
    now.replaceWith(next);
    var state = document.querySelector("header .state"), newer = fresh.querySelector("header .state");
    if (state && newer) { state.replaceWith(newer); }
    document.title = fresh.title;
    document.body.dataset.refresh = fresh.body.dataset.refresh;
    prepare(next);
    // an open row keeps its details until the new ones are here
    next.querySelectorAll("details.row[open] .inside").forEach(function (box) {
      var old = now.querySelector("#" + box.closest(".row").id + " .inside[data-full]");
      if (old) { box.replaceChildren.apply(box, Array.from(old.childNodes)); box.dataset.full = "1"; }
      load(box.closest(".row"));
    });
    row = row && document.getElementById(row.id);
    if (row) { window.scrollBy({ top: row.getBoundingClientRect().top - before, behavior: "instant" }); }      // what somebody reads stays where it is
  }
  function refresh() {
    var typing = document.activeElement && document.activeElement.matches("main input, main select, main textarea");
    if (loading || document.hidden || typing || document.querySelector("form[data-sent]") || String(window.getSelection())) { return; }
    loading = true;
    var mine = turn;
    fetch(location.pathname + location.search, { cache: "no-store" }).then(function (r) {
      if (!r.ok) { throw new Error(r.status); }
      return r.redirected ? "" : r.text();
    }).then(function (text) {
      if (mine !== turn) { return; }          // somebody acknowledged a message meanwhile: this answer is older
      last = Date.now();
      swap(text);
    }).catch(function () {
      // old numbers must not look like new ones
      if (!document.querySelector(".stale")) {
        var p = document.createElement("p");
        p.className = "flash bad stale";
        p.textContent = "No connection to the monitor since " + new Date(last).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) + ". This page is old.";
        document.querySelector("main").prepend(p);
      }
    }).finally(function () { loading = false; });
  }
  // acknowledge or undo without loading the page again; when that fails, the form is sent the normal way
  function acknowledge(form) {
    var mine = ++turn, body = new URLSearchParams(new FormData(form));
    // one after the other, so the last answer knows all clicks
    queue = queue.then(function () { return fetch(form.getAttribute("action"), { method: "POST", body: body, cache: "no-store" }); }).then(function (r) {
      if (!r.ok) { throw new Error(r.status); }
      return r.text();
    }).then(function (text) {
      if (mine !== turn) { return; }          // another click came after this one: its answer knows both
      last = Date.now();
      swap(text);
    }).catch(function () { if (form.isConnected) { form.submit(); } else { location.reload(); } });
  }
  if (every()) {
    setInterval(function () { if (Date.now() - last >= every()) { refresh(); } }, 2000);
    // back from another tab or app: do not show old numbers
    ["visibilitychange", "focus", "online"].forEach(function (e) { (e === "visibilitychange" ? document : window).addEventListener(e, function () { if (Date.now() - last >= 5000) { refresh(); } }); });
  }
  window.addEventListener("pageshow", function (e) {
    document.querySelectorAll("form").forEach(function (f) { delete f.dataset.sent; });
    if (e.persisted && every()) { refresh(); }
  });
})();
