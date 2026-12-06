/* The app shell: switching between the five main tabs (Sources, Entries, Map, Dates, Ask) is not a
 * document navigation. The installed app (Chrome) draws its own loading line at the top for every
 * navigation; this removes it for the tab bar and the sidebar's main links.
 *
 * How it works. The first page loads as always (server-rendered). Tapping another main tab fetches
 * that tab's page once (same-origin GET, the same server route, so deep links, reload and the
 * offline copies are untouched), takes its pane (.panes: the list and the reading area), its
 * sidebar context (.ctx), its title, its body classes and the style sheets and scripts it needs,
 * and shows that in a pane of its own. Panes are kept alive: a tab that was visited is only
 * hidden, so the map (MapLibre) stays alive and is instantly there with its tiles on the next
 * visit, a running Ask answer keeps streaming, and every pane keeps its scroll position.
 * The address changes with plain history.pushState (not the Navigation API's intercept(): Chrome
 * shows its loading line while an intercepted navigation is pending); back/forward (popstate)
 * switch panes.
 *
 * Page scripts: the CSP allows no inline scripts, and scripts of a fetched page do not run when
 * inserted. So each script file is loaded once, as a <script src> element, in document order,
 * and makes itself work on a pane through reeldexPane.define(fn) (boot.js): fn(pane) runs for
 * every pane, once, when it is first shown. Only the shown pane has element ids (the parked ones
 * keep them as data-pid), so document.getElementById finds the shown pane's elements.
 *
 * Fail soft. Anything unexpected (fetch error, status other than 200, a redirect away from the
 * tab, markup that is not a reeldex page, a script that does not load) falls back to the normal
 * navigation to that address. Nothing happens in a saved offline copy (body.is-saved) or without
 * the features used here. */
(function () {
  "use strict";
  // A page the browser only prerenders (a link from an entry page to a tab) starts the shell when
  // it is shown, so the tabs after it are shell tabs too.
  if (document.prerendering) document.addEventListener("prerenderingchange", start, { once: true });
  else start();
  function start() {
  var P = window.reeldexPane;
  var body = document.body;
  if (!P || !window.fetch || !window.DOMParser || !window.URL || !window.Promise || !history.pushState) return;
  if (body.classList.contains("is-saved")) return;
  var shell = document.querySelector(".shell");
  var side = shell && shell.querySelector(".sidebar");
  var first = shell && shell.querySelector(":scope > .panes");
  var ctx0 = side && side.querySelector(".ctx");
  if (!first || !ctx0) return;

  var TABS = "nav.tabbar a.tab, nav.nav a.nav-item";
  var SCROLLERS = ".list-scroll, .reading, .ask-scroll, .dates-scroll, .ask-aside-body, .ctx";
  var DATES_RENEW_MS = 30 * 60 * 1000; // a Dates pane older than this is built anew (a new day, new dates)
  var MEMO_MS = 20000;                 // a tab's page fetched in the background is good for this long
  var FETCH_MS = 10000;

  function keyOf(href) {
    var u;
    try { u = new URL(href, location.href); } catch (e) { return ""; }
    if (u.origin !== location.origin) return "";
    var p = u.pathname;
    if (p === "/") return "sources";
    if (p === "/entries") return "entries";
    if (p === "/map") return "map";
    if (p === "/dates") return "dates";
    if (/^\/ask(\/[0-9A-Za-z-]+)?$/.test(p) && p !== "/ask/send") return "ask";
    return "";
  }
  function bodyKey(el) {
    var m = /(?:^|\s)p-(\w+)/.exec(el.className || "");
    return m ? m[1] : "";
  }
  var key0 = keyOf(location.href);
  if (!key0 || bodyKey(body) !== key0) return; // an entry, the account, the search: ordinary pages

  var recs = {};
  var current = null;
  var tracked = location.href; // the address as the page last set it (popstate has already moved location)
  ["pushState", "replaceState"].forEach(function (m) {
    var orig = history[m];
    history[m] = function () {
      var r = orig.apply(this, arguments);
      tracked = location.href;
      return r;
    };
  });
  recs[key0] = current = {
    key: key0, el: first, ctx: ctx0, url: location.href, title: document.title,
    view: body.getAttribute("data-view") || "", hiddenAt: 0, scroll: null, shown: true, scripts: [],
  };
  window.reeldexShell = { panes: recs, active: true };

  // ---- one page, fetched and taken apart ------------------------------------------------------
  var memo = {};
  function fetchPage(key, href) {
    var ctl = typeof AbortController === "function" ? new AbortController() : null;
    var timer = ctl ? setTimeout(function () { ctl.abort(); }, FETCH_MS) : 0;
    return fetch(href, {
      credentials: "same-origin", headers: { Accept: "text/html", "X-Reeldex-Shell": "1" },
      signal: ctl ? ctl.signal : undefined,
    }).then(function (r) {
      clearTimeout(timer);
      if (r.status !== 200) throw new Error("status " + r.status);
      if ((r.headers.get("Content-Type") || "").indexOf("text/html") !== 0) throw new Error("not html");
      if (keyOf(r.url) !== key) throw new Error("redirected to " + r.url);
      return r.text().then(function (text) { return { text: text, url: r.url }; });
    }, function (e) { clearTimeout(timer); throw e; });
  }
  function takeMemo(key, href) {
    var m = memo[key];
    delete memo[key];
    return m && m.href === href && Date.now() - m.at < MEMO_MS ? m.promise : null;
  }

  function absolute(u) { return new URL(u, location.href).href; }
  function loadedScripts() {
    var set = {};
    Array.prototype.forEach.call(document.querySelectorAll("script[src]"), function (s) { set[s.src] = 1; });
    return set;
  }
  function loadedStyles() {
    var set = {};
    Array.prototype.forEach.call(document.querySelectorAll("link[rel~=stylesheet]"), function (l) { set[l.href] = 1; });
    return set;
  }

  function build(key, page) {
    var doc = new DOMParser().parseFromString(page.text, "text/html");
    var pane = doc.querySelector(".shell > .panes");
    var ctx = doc.querySelector(".shell > .sidebar .ctx");
    if (!pane || !ctx || !doc.querySelector(".shell > .tabbar") || !pane.querySelector("main#main")) throw new Error("unexpected markup");
    if (doc.body.classList.contains("is-saved") || bodyKey(doc.body) !== key) throw new Error("unexpected page");
    if (doc.documentElement.lang !== document.documentElement.lang) throw new Error("language changed");
    var have = loadedScripts(), seen = {}, scripts = [];
    Array.prototype.forEach.call(doc.querySelectorAll("body script[src]"), function (s) {
      var u = absolute(s.getAttribute("src"));
      if (!have[u] && !seen[u]) { seen[u] = 1; scripts.push(u); }
    });
    Array.prototype.forEach.call(pane.querySelectorAll("script"), function (s) { s.parentNode.removeChild(s); });
    var styles = [];
    Array.prototype.forEach.call(doc.querySelectorAll("head link[rel~=stylesheet]"), function (l) { styles.push(absolute(l.getAttribute("href"))); });
    // counts beside the sidebar's main links come with the page
    var counts = {};
    Array.prototype.forEach.call(doc.querySelectorAll(".sidebar nav.nav a.nav-item"), function (a) {
      var n = a.querySelector(".n");
      if (n) counts[keyOf(a.getAttribute("href"))] = n.textContent;
    });
    var rec = {
      key: key, el: document.adoptNode(pane), ctx: document.adoptNode(ctx), url: page.url, title: doc.title,
      view: doc.body.getAttribute("data-view") || "", hiddenAt: 0, scroll: null, shown: false, scripts: scripts, styles: styles,
      counts: counts,
    };
    rec.el.hidden = true;
    rec.ctx.hidden = true;
    return rec;
  }

  function ensureStyles(rec) {
    var have = loadedStyles();
    var waits = (rec.styles || []).filter(function (u) { return !have[u]; }).map(function (u) {
      return new Promise(function (done) {
        var l = document.createElement("link");
        l.rel = "stylesheet";
        l.href = u;
        l.onload = l.onerror = function () { done(); };
        setTimeout(done, 4000); // never hold the tab for a style sheet
        document.head.appendChild(l);
      });
    });
    return Promise.all(waits);
  }
  var inflight = {};
  function loadScripts(urls) {
    return urls.reduce(function (chain, u) {
      return chain.then(function () {
        if (inflight[u]) return inflight[u];   // loading already (the warm-up): wait for that one
        if (loadedScripts()[u]) return null;
        return (inflight[u] = new Promise(function (done, fail) {
          var s = document.createElement("script");
          s.src = u;
          s.async = false;
          s.onload = function () { done(); };
          s.onerror = function () { delete inflight[u]; s.parentNode.removeChild(s); fail(new Error("script " + u)); };
          document.body.appendChild(s);
        }));
      });
    }, Promise.resolve());
  }

  // ---- parking and showing --------------------------------------------------------------------
  function park(rec) {
    var scrolls = [];
    Array.prototype.forEach.call(rec.el.querySelectorAll(SCROLLERS), function (n) { if (n.scrollTop) scrolls.push([n, n.scrollTop]); });
    [rec.el, rec.ctx].forEach(function (root) {
      if (root.matches(SCROLLERS) && root.scrollTop) scrolls.push([root, root.scrollTop]);
    });
    rec.scroll = { y: window.pageYOffset, els: scrolls };
    rec.hiddenAt = Date.now();
    rec.url = tracked; // where the pane stood (its own replaceState calls, e.g. the live filter, count)
    var a = document.activeElement;
    if (a && a !== body && (rec.el.contains(a) || rec.ctx.contains(a)) && a.blur) a.blur();
    parkIds(rec);
    rec.el.hidden = true;
    rec.ctx.hidden = true;
    rec.el.dispatchEvent(new CustomEvent("reeldex:panehidden"));
  }
  function parkIds(rec) {
    [rec.el, rec.ctx].forEach(function (root) {
      Array.prototype.forEach.call(root.querySelectorAll("[id]"), function (n) {
        n.setAttribute("data-pid", n.id);
        n.removeAttribute("id");
      });
    });
  }
  function unparkIds(rec) {
    [rec.el, rec.ctx].forEach(function (root) {
      Array.prototype.forEach.call(root.querySelectorAll("[data-pid]"), function (n) {
        n.id = n.getAttribute("data-pid");
        n.removeAttribute("data-pid");
      });
    });
  }
  function unpark(rec) {
    unparkIds(rec);
    unstage(rec);
    rec.el.hidden = false;
    rec.ctx.hidden = false;
  }
  function discard(rec) {
    rec.el.dispatchEvent(new CustomEvent("reeldex:panedestroy"));
    if (rec.el.parentNode) rec.el.parentNode.removeChild(rec.el);
    if (rec.ctx.parentNode) rec.ctx.parentNode.removeChild(rec.ctx);
    if (recs[rec.key] === rec) delete recs[rec.key];
  }
  function marks(rec) {
    Array.prototype.forEach.call(document.querySelectorAll(TABS), function (a) {
      if (keyOf(a.getAttribute("href")) === rec.key) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
    });
    var c = rec.counts || {};
    Array.prototype.forEach.call(side.querySelectorAll("nav.nav a.nav-item"), function (a) {
      var n = a.querySelector(".n"), k = keyOf(a.getAttribute("href"));
      if (n && c[k] !== undefined) n.textContent = c[k];
    });
  }
  function focusPane(rec) {
    var t = null, c = rec.el.querySelectorAll("h1, h2.list-title, .list-title");
    for (var i = 0; i < c.length && !t; i++) if (c[i].getClientRects().length) t = c[i];
    if (!t) t = rec.el.querySelector("main");
    if (!t) return;
    if (!t.hasAttribute("tabindex")) t.setAttribute("tabindex", "-1");
    try { t.focus({ preventScroll: true }); } catch (e) { /* nothing to focus */ }
  }

  function place(rec) {
    if (rec.el.parentNode) return;
    var anchor = shell.querySelector(":scope > .panes");
    if (anchor) anchor.parentNode.insertBefore(rec.el, anchor.nextSibling);
    else shell.insertBefore(rec.el, shell.querySelector(":scope > nav.tabbar"));
    var cAnchor = side.querySelector(".ctx");
    if (cAnchor) cAnchor.parentNode.insertBefore(rec.ctx, cAnchor.nextSibling);
    else side.insertBefore(rec.ctx, side.querySelector(".acct-wrap"));
  }

  // opts: push (new history entry), replaceOld (the pane this one takes the place of), keepScroll
  function mark(n) { try { performance.mark("rx:shell:" + n); } catch (e) { /* ignore */ } } // read by the timing harness
  function enter(rec, opts) {
    var prev = current, again = rec.shown;
    var stale = rec.hiddenAt ? Date.now() - rec.hiddenAt : 0;
    mark("enter");
    if (prev && prev !== rec) park(prev);
    mark("parked");
    place(rec);
    current = rec;
    unpark(rec);
    body.className = body.className.replace(/(^|\s)p-\w+/g, "") + " p-" + rec.key;
    body.setAttribute("data-view", rec.view);
    document.title = rec.title;
    marks(rec);
    if (opts.push) { history.pushState({ rxShell: 1 }, "", rec.url); opts.pushed = true; }
    rec.url = location.href;
    tracked = location.href;
    if (rec.scroll && (again || opts.keepScroll)) {
      window.scrollTo(0, rec.scroll.y);
      rec.scroll.els.forEach(function (p) { p[0].scrollTop = p[1]; });
    } else window.scrollTo(0, 0);
    rec.shown = true;
    mark("unparked");
    P.activate(rec.el);
    mark("activated");
    if (again) {
      rec.el.dispatchEvent(new CustomEvent("reeldex:paneshown", { detail: { stale: stale } }));
      if (rec.el.querySelector("#list-body")) document.dispatchEvent(new Event("listswap")); // queued links, selection
    }
    mark("shown");
    if (!opts.quiet) focusPane(rec);
    mark("focused");
  }

  // ---- switching (one at a time) ---------------------------------------------------------------
  var queue = Promise.resolve();
  function show(key, opts) {
    // the map pane is being built in the background: take it when it is there (or build as usual if not)
    if (staging && key === "map") return staging.then(function () { return show(key, opts); });
    var rec = recs[key], fresh = !!opts.fresh;
    if (rec && !fresh && key === "dates" && rec.hiddenAt && Date.now() - rec.hiddenAt > DATES_RENEW_MS) fresh = true;
    if (rec && !fresh) {
      if (rec === current) return Promise.resolve(rec);
      enter(rec, opts);
      return Promise.resolve(rec);
    }
    var href = opts.url;
    var pending = (!fresh && takeMemo(key, href)) || fetchPage(key, href);
    return pending.then(function (page) {
      var next = build(key, page);
      return ensureStyles(next).then(function () {
        var old = recs[key];
        var replaced = !!old && old === current;   // the pane on screen is built anew in place
        if (old) {
          if (replaced) { next.scroll = { y: window.pageYOffset, els: [] }; current = null; }
          discard(old);
        }
        recs[key] = next;
        opts.quiet = opts.quiet || replaced;
        opts.keepScroll = replaced && !opts.push;
        enter(next, opts);
        return loadScripts(next.scripts).then(function () {
          P.activate(next.el);
          if (next.el.querySelector("#list-body")) document.dispatchEvent(new Event("listswap"));
          return next;
        });
      });
    });
  }

  function fallbackNav(href, pushed) {
    if (pushed) location.replace(href); else location.assign(href);
  }
  function go(key, href) {
    var cur = current;
    if (cur && cur.key === key) {
      // the tab you are on: back to its top; a filtered view returns to the plain tab (as a link would)
      var here = new URL(location.href), want = new URL(href, location.href);
      if (here.pathname === want.pathname && here.search === want.search) {
        window.scrollTo(0, 0);
        document.dispatchEvent(new Event("listrefresh"));
        return;
      }
      return visit(key, href, { url: href, push: true, fresh: true });
    }
    var rec = recs[key];
    visit(key, href, { url: rec ? rec.url : href, push: true });
  }
  function visit(key, href, opts) {
    queue = queue.then(function () {
      return show(key, opts).catch(function (e) {
        if (window.console) console.warn("shell: falling back to a page load", e && e.message);
        fallbackNav(opts.pushed ? location.href : opts.url, opts.pushed);
      });
    });
  }

  document.addEventListener("click", function (ev) {
    if (ev.defaultPrevented || ev.button !== 0 || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
    var a = ev.target.closest && ev.target.closest(TABS);
    if (!a || (a.target && a.target !== "_self") || a.hasAttribute("download")) return;
    var key = keyOf(a.href);
    if (!key) return;
    ev.preventDefault();
    go(key, a.href);
  });

  window.addEventListener("popstate", function () {
    var key = keyOf(location.href);
    if (!key) return;
    var rec = recs[key], now = location.href;
    if (current && current.key === key) { current.url = now; tracked = now; return; }
    var rel = function (h) { var u = new URL(h, location.href); return u.pathname + u.search; };
    // a list pane whose own address differs from this history entry shows what that entry names
    var fresh = !!rec && (key === "sources" || key === "entries") && rel(rec.url) !== rel(now);
    queue = queue.then(function () {
      return show(key, { url: now, push: false, fresh: fresh }).catch(function (e) {
        if (window.console) console.warn("shell: reloading", e && e.message);
        location.reload();
      });
    });
  });
  // (a popstate that stays on the same pane: its own script (map category, calendar view) handles it)

  // ---- hooks for the page scripts ---------------------------------------------------------------
  function recOf(pane) {
    for (var k in recs) if (recs[k].el === pane) return recs[k];
    return null;
  }
  P.setUrl = function (pane, url) { var r = recOf(pane); if (r) r.url = new URL(url, location.href).href; };
  // build this pane anew from the server (the places changed, say)
  P.refresh = function (pane) {
    var r = recOf(pane);
    if (!r) return;
    if (r !== current) { discard(r); return; }
    queue = queue.then(function () { return show(r.key, { url: location.href, push: false, fresh: true, quiet: true }); })
      .catch(function () { location.reload(); });
  };

  // ---- the map pane, built in the background -------------------------------------------------------
  // The first visit to the Map tab would otherwise build the map after the tap (about a second: the
  // page, MapLibre, the style, the first tiles). Once the page is idle the shell builds the pane
  // ahead: it sits in the page laid out at its real size but invisible and untouchable (visibility:
  // hidden, inert; MapLibre cannot draw into a display:none box), the map starts and loads its tiles,
  // and the tap only shows it. Until then it is parked like any hidden pane: no ids, no focus, no
  // history. A tap while it is still being built waits for it (never slower than building on the tap).
  var staging = null;
  function unstage(rec) {
    if (!rec.staged) return;
    rec.staged = false;
    ["data-staged", "data-hold", "data-view", "inert"].forEach(function (a) { rec.el.removeAttribute(a); });
    rec.el.style.contentVisibility = "";
  }
  function stageMap(href) {
    if (recs.map || (current && current.key === "map") || staging || !document.querySelector("nav.tabbar")) return;
    var done, next = null, abort = new Error("not needed");
    staging = new Promise(function (r) { done = r; });
    var needed = function () { if (recs.map || !current || current.key === "map") throw abort; };
    (takeMemo("map", href) || fetchPage("map", href)).then(function (page) {
      needed();
      next = build("map", page);
      if (!next.el.querySelector('#map[data-map="large"]')) throw new Error("no map");
      return ensureStyles(next);
    }).then(function () {
      needed();
      next.staged = true;
      parkIds(next);
      next.el.setAttribute("data-staged", "1");
      next.el.setAttribute("data-hold", "1");
      next.el.setAttribute("data-view", "map");
      next.el.setAttribute("inert", "");
      recs.map = next;  // (its hidden flag stays set: the style sheet lays it out all the same)
      place(next);
      return loadScripts(next.scripts);
    }).then(function () {
      // the map code runs on the pane with real ids, just for this moment; the shown pane's ids of
      // the same names step aside (and come back at once, before anything is drawn)
      var aside = [];
      Array.prototype.forEach.call(next.el.querySelectorAll("[data-pid]"), function (n) {
        var o = document.getElementById(n.getAttribute("data-pid"));
        if (o && o !== n) { o.removeAttribute("id"); aside.push([o, n.getAttribute("data-pid")]); }
      });
      unparkIds(next);
      next.el.removeAttribute("data-hold");
      try { P.prime(next.el); }
      finally {
        parkIds(next);
        aside.forEach(function (a) { a[0].id = a[1]; });
      }
      // once its map has loaded everything, the pane stops being laid out and painted (it would
      // cost the first paint of the tab the owner is on); the canvas keeps its picture and size
      next.el.addEventListener("reeldex:settled", function () {
        if (next.staged) next.el.style.contentVisibility = "hidden";
      });
      next.shown = true;            // a pane that has run: entering it sends "paneshown" (category, freshness)
      next.hiddenAt = Date.now();
      next.scroll = { y: 0, els: [] };
      mark("staged");
    }).catch(function (e) {
      if (e !== abort && window.console) console.warn("shell: map pane not prepared", e && e.message);
      if (next && recs.map === next && next.staged) { unstage(next); discard(next); }
    }).then(function () { staging = null; done(); });
  }

  // ---- warm-up: the other tabs' pages and files, fetched once the page is loaded and idle ----------
  // Fetching a file ahead puts it in the browser's cache and the worker's (a <link rel=preload>
  // would log a warning whenever the tab is not opened soon).
  function hint(href) {
    fetch(href, { credentials: "same-origin" }).then(function (r) { return r.arrayBuffer(); }).catch(function () {});
  }
  // What the map asks for first (map.js): the sprite of the theme, the first glyph ranges and the
  // header of the tile file. Fetched ahead they wait in the caches, so the first visit has them at once.
  function warmMap(el) {
    var flavour = window.reeldexTheme ? window.reeldexTheme.effective() : "light";
    var base = "/static/vendor/";
    ["sprites/" + flavour + "@2x.json", "sprites/" + flavour + "@2x.png",
      "fonts/Noto%20Sans%20Regular/0-255.pbf", "fonts/Noto%20Sans%20Medium/0-255.pbf", "fonts/Noto%20Sans%20Italic/0-255.pbf"
    ].forEach(function (f) { hint(base + f); });
    if (el.getAttribute("data-tiles-url")) {
      fetch(el.getAttribute("data-tiles-url"), { credentials: "same-origin", headers: { Range: "bytes=0-16383" } })
        .then(function (r) { return r.arrayBuffer(); }).catch(function () {});
    }
  }
  function warm() {
    try {
      if (navigator.onLine === false || (navigator.connection && navigator.connection.saveData)) return;
      var tabs = {};
      Array.prototype.forEach.call(document.querySelectorAll("nav.tabbar a.tab"), function (a) {
        var k = keyOf(a.href);
        if (k && !recs[k]) tabs[k] = a.href;
      });
      var libs = [];
      var keys = Object.keys(tabs).sort(function (a, b) { return (a === "map") - (b === "map"); });
      keys.reduce(function (chain, k) {
        return chain.then(function () {
          var p = fetchPage(k, tabs[k]);
          memo[k] = { href: tabs[k], at: Date.now(), promise: p };
          return p.then(function (page) {
            var doc = new DOMParser().parseFromString(page.text, "text/html");
            var haveS = loadedScripts(), haveC = loadedStyles();
            Array.prototype.forEach.call(doc.querySelectorAll("head link[rel~=stylesheet]"), function (l) {
              var u = absolute(l.getAttribute("href"));
              if (!haveC[u]) hint(u);
            });
            var big = doc.querySelector('#map[data-map="large"][data-tiles="1"]');
            if (big) warmMap(big);
            Array.prototype.forEach.call(doc.querySelectorAll("body script[src]"), function (s) {
              var u = absolute(s.getAttribute("src"));
              if (haveS[u]) return;
              // the libraries (map, calendar) only define globals: run them now, so the first
              // visit does not pay for parsing them; the pages' own scripts are only fetched
              if (u.indexOf("/static/vendor/") >= 0) libs.push(u); else hint(u);
            });
          });
        }).catch(function () { delete memo[k]; });
      }, Promise.resolve()).then(function () {
        // the map's libraries wait for the map to be idle, so the visible tab is never disturbed
        return loadScripts(libs.filter(function (u, i) { return libs.indexOf(u) === i; }));
      }).then(function () {
        if (!tabs.map) return;
        var go = function () { stageMap(tabs.map); };
        if (typeof requestIdleCallback === "function") requestIdleCallback(go, { timeout: 3000 }); else setTimeout(go, 500);
      }).catch(function () {});
    } catch (e) { /* a warm-up must never matter */ }
  }
  var idle = function () {
    var go = function () {
      setTimeout(function () {
        if (typeof requestIdleCallback === "function") requestIdleCallback(warm, { timeout: 4000 }); else warm();
      }, 1500);
    };
    var big = document.querySelector('#map[data-map="large"]');
    var run = function () { if (document.readyState === "complete") go(); else window.addEventListener("load", go); };
    if (big && !big.hasAttribute("data-map-idle")) {
      var once = function () { run(); };
      document.addEventListener("reeldex:mapidle", once, { once: true });
      setTimeout(once, 8000);
    } else run();
  };
  idle();
  }
})();
