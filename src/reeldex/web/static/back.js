/* Android back button, installed app only (display-mode: standalone). In a normal browser tab
 * this file does nothing and history is left alone.
 *
 * Goal: back never throws you out of the app by accident. Inner page -> the page you came from;
 * a top-level section (Entries, Map, Dates, Ask, Search, Account) -> the main screen "/"; no in-app page
 * behind you (deep link, share target, fresh start) -> the main screen; on the main screen the
 * first back only shows a toast and a second one within 2 s leaves.
 *
 * How: a "guard" history entry. Entries cannot be inserted below the current one, so instead the
 * page pushes a copy of itself on top (state {rxGuard: 1}). Back pops the guard and lands on the
 * entry below (the "base", no rxGuard in its state) in the SAME document; popstate fires and we
 * decide where the user really goes. Guards stay in history when you navigate on, so returning to
 * a page lands on its guard again (armed, nothing to do). A reload keeps history.state, so it
 * never stacks a second guard. CloseWatcher was considered and rejected: it needs the same user
 * activation, is Chromium-only, and does not help with the "which page next" decision.
 *
 * Chrome's history manipulation intervention marks entries added without a user gesture as
 * skippable for back. So the guard is pushed only after the document has had a real user
 * activation (first pointer/touch/key event that carries one, or navigator.userActivation.hasBeenActive). Until then
 * (a deep link the user has not touched yet) back can still leave: unavoidable.
 *
 * Other scripts must keep history.state when they replaceState (app.js, ask.js do), and may push
 * states derived from it (the picture viewer does; its entry also carries rxGuard, harmless). */
(function () {
  "use strict";
  var standalone = false;
  try { standalone = window.matchMedia("(display-mode: standalone)").matches; } catch (e) { /* ignore */ }
  if (!standalone || !history.pushState) return;

  var WINDOW_MS = 2000;
  var TOP = { "/entries": 1, "/map": 1, "/dates": 1, "/ask": 1, "/search": 1, "/account": 1 };
  var nav = window.navigation && window.navigation.entries ? window.navigation : null;
  var armed = false, exitUntil = 0, toastTimer = null, toastEl = null;

  function store(op, key, val) {
    try {
      if (op === "set") sessionStorage.setItem(key, val);
      else if (op === "del") sessionStorage.removeItem(key);
      else return sessionStorage.getItem(key);
    } catch (e) { /* private or blocked storage */ }
    return null;
  }
  function msg() {
    try { return JSON.parse(document.body.getAttribute("data-msgs") || "{}").back_again; } catch (e) { return null; }
  }
  function toast() {
    if (!toastEl) {
      toastEl = document.createElement("div");
      toastEl.className = "toast";
      toastEl.setAttribute("role", "status");
      toastEl.setAttribute("aria-live", "polite");
      document.body.appendChild(toastEl);
    }
    toastEl.textContent = msg() || "Press back again to close";
    toastEl.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { toastEl.classList.remove("show"); }, WINDOW_MS);
  }
  function ours(entry) {
    try {
      var u = new URL(entry.url);
      return u.origin === location.origin && u.pathname.indexOf("/oauth2") !== 0;
    } catch (e) { return false; }
  }
  function path(entry) { try { return new URL(entry.url).pathname; } catch (e) { return ""; } }

  function arm() {
    if (armed) return;
    var s = history.state;
    if (!s || !(s.rxGuard || s.reeldexViewer)) history.pushState(Object.assign({}, s, { rxGuard: 1 }), "");
    armed = true;
  }
  var EVENTS = ["pointerdown", "pointerup", "touchend", "click", "keydown"];
  function armOnActivation() {
    var ua = navigator.userActivation;
    if (ua && ua.hasBeenActive) { arm(); return; }
    // First event that really carries a user activation (the browser sets it per event type,
    // so wait for the one where isActive is true; without the API any click or key will do).
    var go = function () {
      if (ua && !ua.isActive) return;
      EVENTS.forEach(function (n) { removeEventListener(n, go, true); });
      arm();
    };
    EVENTS.forEach(function (n) { addEventListener(n, go, true); });
  }

  // history.back() does nothing on the very first entry of an installed app, only the system's
  // own back closes it. So at the first entry the toast window runs WITHOUT a guard, and the
  // next press really leaves; once the window is over the guard comes back.
  function atStart() { return !!(nav && nav.currentEntry && nav.currentEntry.index === 0); }
  function stayUnguarded() {
    toast();
    setTimeout(function () { if (!armed) arm(); }, WINDOW_MS);
  }

  // Leaving from the main screen. If other pages sit below it, walk to the very first entry and
  // go back once more from there (a flag in sessionStorage tells that page to do so).
  function leave() {
    if (nav && nav.currentEntry.index > 0) {
      var first = nav.entries()[0];
      if (ours(first)) {
        store("set", "rxExit", String(Date.now()));
        nav.traverseTo(first.key);
        return;
      }
    }
    history.back();
  }
  function pendingExit() {
    var t = +store("get", "rxExit");
    if (!t) return false;
    store("del", "rxExit");
    if (Date.now() - t > 3000) return false;
    if (atStart()) stayUnguarded(); else history.back();
    return true;
  }

  function onBase() {
    var p = location.pathname;
    if (p === "/") {
      if (Date.now() < exitUntil) { exitUntil = 0; leave(); return; }
      if (atStart()) { stayUnguarded(); return; }
      exitUntil = Date.now() + WINDOW_MS;
      toast();
      armed = false; arm(); // re-armed: a later single press shows the toast again
      return;
    }
    if (nav) {
      var list = nav.entries(), cur = nav.currentEntry.index;
      if (TOP[p]) {
        for (var i = cur - 1; i >= 0; i--) {
          if (ours(list[i]) && path(list[i]) === "/") { history.go(i - cur); return; }
        }
      } else if (cur > 0 && ours(list[cur - 1])) { history.back(); return; }
    } else if (!TOP[p] && document.referrer && new URL(document.referrer).origin === location.origin) {
      history.back(); return;
    }
    location.replace("/");
  }

  addEventListener("popstate", function () {
    var s = history.state;
    if (s && (s.rxGuard || s.reeldexViewer)) { armed = true; return; }
    armed = false;
    if (pendingExit()) return;
    onBase();
  });
  addEventListener("pageshow", function (ev) {
    if (!ev.persisted) return;
    armed = false;
    if (pendingExit()) return;
    var s = history.state;
    if (s && s.rxGuard) armed = true; else armOnActivation();
  });

  if (!pendingExit()) {
    var s0 = history.state;
    if (s0 && s0.rxGuard) armed = true; else armOnActivation();
  }
})();
