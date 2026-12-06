// Runs in <head> before first paint.
(function () {
  var root = document.documentElement;
  root.classList.add("js"); // lets CSS tell "JS available" from "no JS"

  // Browser / status-bar colour follows the Appearance setting, not only the OS setting.
  var COLORS = { light: "#FAF9F7", dark: "#191816" }; // --bg in tokens.css
  function paint(kind) {
    var c = COLORS[kind] || COLORS.light;
    var metas = document.querySelectorAll('meta[name="theme-color"]');
    for (var i = 0; i < metas.length; i++) metas[i].setAttribute("content", c);
  }
  // Page-to-page motion is the CSS cross-document view transition (@view-transition in app.css),
  // a progressive enhancement: browsers without it just navigate. These hooks only steer it.
  // They live here, not in app.js, because pagereveal can fire before a deferred script runs.
  function isMap(url) {
    try { return new URL(url, location.href).pathname === "/map"; } catch (e) { return false; }
  }
  // The map page never animates in or out: its canvas must load and paint undisturbed.
  window.addEventListener("pageswap", function (e) {
    try {
      var a = e.activation;
      if (e.viewTransition && a && ((a.from && isMap(a.from.url)) || (a.entry && isMap(a.entry.url)))) e.viewTransition.skipTransition();
    } catch (x) {}
  });
  window.addEventListener("pagereveal", function (e) {
    var vt = e.viewTransition;
    if (!vt) return;
    try {
      if (isMap(location.href)) { vt.skipTransition(); return; }
      var a = window.navigation && window.navigation.activation;
      if (a && a.navigationType === "traverse") { // back/forward: slide the other way on phones
        root.classList.add("vt-back");
        vt.finished.then(function () { root.classList.remove("vt-back"); }, function () { root.classList.remove("vt-back"); });
      }
    } catch (x) {}
  });

  // A page the browser prerenders (Speculation Rules, see app.js) runs hidden before the tab is
  // opened. Work that must only happen for a page the owner actually looks at (a live stream,
  // polling, registering the worker) goes through this: it runs now, or at activation.
  window.reeldexWhenShown = function (fn) {
    if (document.prerendering) document.addEventListener("prerenderingchange", function () { fn(); }, { once: true });
    else fn();
  };

  // ---- panes (the app shell, see shell.js) ------------------------------------------------------
  // A page script that works on "the page" defines its setup as a function of the pane it works on:
  //   reeldexPane.define(function (pane) { ... });
  // The function runs once per pane: now for the pane on screen, later for a pane the shell shows
  // for the first time. A pane is the .panes element; the shell keeps one per main tab and only the
  // shown one has ids (the hidden ones are parked as data-pid), so document.getElementById finds
  // the shown pane's elements. A shown pane gets "reeldex:paneshown" (detail.stale: ms it was
  // hidden), a hidden one "reeldex:panehidden", one the shell throws away "reeldex:panedestroy".
  // Without the shell there is one pane for the life of the page.
  var inits = [], ran = [], shown = null;
  function runInit(pane, fn) {
    var i = ran.indexOf(pane), done;
    if (i < 0) { ran.push(pane); done = []; ran.push(done); } else done = ran[i + 1];
    if (done.indexOf(fn) >= 0) return;
    done.push(fn);
    try { fn(pane); } catch (e) { if (window.console) console.error("pane init", e); }
  }
  window.reeldexPane = {
    current: function () { return shown || (shown = document.querySelector(".panes") || document.body); },
    isActive: function (pane) { return !!pane && pane === window.reeldexPane.current() && !pane.hidden; },
    define: function (fn) {
      inits.push(fn);
      var pane = window.reeldexPane.current();
      if (pane) runInit(pane, fn);
    },
    // the shell calls this once a pane is on screen: every definition runs on it (once)
    activate: function (pane) {
      shown = pane;
      inits.slice().forEach(function (fn) { runInit(pane, fn); });
    },
    // the shell calls this for a pane it has built in the background (still hidden): every
    // definition runs on it (once), without the pane becoming the shown one
    prime: function (pane) { inits.slice().forEach(function (fn) { runInit(pane, fn); }); },
    setUrl: function () {},                       // the shell replaces these two
    refresh: function () { location.reload(); },
  };

  if (window.reeldexTheme) paint(window.reeldexTheme.effective());
  root.addEventListener("themechange", function (e) { paint(e.detail); });
})();
