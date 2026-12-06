/* reeldex service worker. Jobs: (1) show a designed offline page when a navigation fails for lack
 * of network, (2) keep versioned static assets so that page can render, (3) offline reading: a
 * bounded saved copy of the library list (/entries), of the what-is-on page (/dates, with the calendar's events by month), of opened
 * entries (/entries/<id>) and of the
 * frames and entry photos those pages show, used only when the network fails.
 * Never cached: any other HTML page (Ask, settings, account, map...), JSON, the signed-in user's
 * profile photo, auth redirects (only a plain 200 that carries the account header is stored),
 * anything not same-origin GET. Map tile Range responses have their own bounded cache (see
 * tileResponse). The reading cache belongs to one account (see the reading section below).
 * Navigations go straight to the network; the worker only steps in when the network is gone.
 * __VERSION__ and __PRECACHE__ are filled in by the server (a hash of the static files). */
"use strict";
var VERSION = "__VERSION__";
var CACHE = "reeldex-static-" + VERSION;
var OFFLINE = "/offline";
var PRECACHE = __PRECACHE__;
var WARM = __WARM__;  // the map library: fetched in the background so the first /map open is fast
var TILES = "/tiles/basemap.pmtiles";
var TILE_CACHE = "reeldex-tiles";  // survives worker versions; emptied when the basemap's ETag changes
var TILE_MAX = 500;               // entries (about 70 KB each): the oldest are evicted first
var TILE_TTL = 7 * 24 * 3600 * 1000;
var tileEtag = null;
var READ_CACHE = "reeldex-reading"; // survives worker versions; one account only; see below
var READ_PAGES_MAX = 100;          // /entries, /dates + entry pages
var READ_EVENTS_MAX = 36;          // /dates/events answers (one per calendar month looked at)
var READ_IMAGES_MAX = 300;         // frames and entry photos (small thumbnails mostly)
var ACCOUNT_HEADER = "X-Reeldex-Account"; // opaque per-account value, a partition key (not auth)
var PURGE_HEADER = "X-Reeldex-Purge";     // sent with the goodbye page after an account deletion

self.addEventListener("install", function (event) {
  event.waitUntil(
    caches.open(CACHE).then(function (cache) {
      // the offline page is only stored if it is the real page (not a login redirect)
      return fetch(OFFLINE, { credentials: "same-origin", redirect: "manual" }).then(function (res) {
        if (!res.ok || res.type !== "basic") throw new Error("offline page unavailable");
        return cache.put(OFFLINE, res);
      }).then(function () { return cache.addAll(PRECACHE); }).then(function () {
        // the bare share screen, so sharing still works offline (its script queues the link);
        // best effort: a failure here must not stop the worker from installing
        return fetch("/share", { credentials: "same-origin", redirect: "manual" }).then(function (res) {
          if (res.ok && res.type === "basic") return cache.put("/share", res);
        }).catch(function () {});
      });
    }).then(function () { return self.skipWaiting(); })
  );
});

self.addEventListener("activate", function (event) {
  event.waitUntil(
    // navigation preload: the page request starts while a cold worker boots, not after
    Promise.resolve(self.registration.navigationPreload && self.registration.navigationPreload.enable())
      .catch(function () {}).then(function () { return caches.keys(); }).then(function (keys) {
      // old static caches go; the tile and reading caches belong to no worker version and stay
      return Promise.all(keys.filter(function (k) {
        return k.indexOf("reeldex-static-") === 0 && k !== CACHE;
      })
        .map(function (k) { return caches.delete(k); }));
    }).then(function () { return self.clients.claim(); }).then(function () {
      // best effort and not awaited: never delays activation
      caches.open(CACHE).then(function (c) {
        return Promise.all(WARM.map(function (u) {
          return c.match(u).then(function (hit) { return hit || c.add(u); }).catch(function () {});
        }));
      });
    })
  );
});

// Tile Range responses (206) cannot go into the Cache API as they are, so each is stored as a plain
// 200 under a synthetic URL and rebuilt on a hit. The first bytes (the PMTiles header) always go to
// the network: that is where a replaced basemap shows up (new ETag), which empties the cache.
function tileKey(range) { return new Request(self.location.origin + "/__tile?" + encodeURIComponent(range)); }

function fromCache(h) {
  return new Response(h.body, { status: 206, headers: {
    "Content-Range": h.headers.get("x-content-range"),
    "Content-Type": h.headers.get("Content-Type") || "application/octet-stream" } });
}

function storeTile(cache, key, res, buf) {
  var etag = res.headers.get("ETag") || "";
  var meta = tileKey("meta");
  var same = tileEtag === etag;
  tileEtag = etag;
  var check = same ? Promise.resolve(true) : cache.match(meta).then(function (old) {
    return !!old && old.headers.get("ETag") === etag;
  });
  return check.then(function (ok) {
    if (ok) return null;
    return cache.keys().then(function (ks) { return Promise.all(ks.map(function (k) { return cache.delete(k); })); })
      .then(function () { return cache.put(meta, new Response("", { headers: { "ETag": etag } })); });
  }).then(function () {
    return cache.put(key, new Response(buf, { headers: {
      "x-content-range": res.headers.get("Content-Range") || "", "x-cached-at": String(Date.now()),
      "Content-Type": res.headers.get("Content-Type") || "application/octet-stream" } }));
  }).then(function () { return cache.keys(); }).then(function (ks) {
    return Promise.all(ks.slice(0, Math.max(0, ks.length - TILE_MAX)).map(function (k) { return cache.delete(k); }));
  });
}

function tileResponse(req) {
  var range = req.headers.get("Range");
  var m = range && /^bytes=(\d+)-(\d+)$/.exec(range);
  if (!m) return fetch(req);
  var key = tileKey(range);
  return caches.open(TILE_CACHE).then(function (cache) {
    return (m[1] === "0" ? Promise.resolve(undefined) : cache.match(key)).then(function (h) {
      if (h && Date.now() - Number(h.headers.get("x-cached-at")) < TILE_TTL) return fromCache(h);
      return fetch(req).then(function (res) {
        // only a genuine same-origin 206 is stored: never a login redirect or an error page
        if (res.status !== 206 || res.type !== "basic" || res.redirected) return res;
        res.clone().arrayBuffer().then(function (buf) {
          if (buf.byteLength <= 1048576) return storeTile(cache, key, res, buf);
        }).catch(function () {});
        return res;
      }).catch(function (err) { return h ? fromCache(h) : Promise.reject(err); });
    });
  });
}

// ---- offline reading ------------------------------------------------------------------------
// One account's pages. Stored under their plain path (no query): /entries, /dates and /entries/<uuid>, plus
// /media/frame/<uuid>, /media/entry-image/<uuid>/<size> and /media/entry-auto/<token>/<size>.
// A meta entry holds the account value
// the cache was written for; when a private response arrives for another account, everything is
// deleted first. The value is a partition key only; it proves nothing about who the user is.
// Every store goes through one queue so purge and write cannot interleave. Nothing here may break
// a page: all failures are swallowed.
var UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}";
var ENTRY_PATH = new RegExp("^/entries/" + UUID + "$", "i");
var IMAGE_PATH = new RegExp("^/media/(frame/" + UUID + "|entry-image/" + UUID + "/\\d+|entry-auto/[0-9a-f]{32}/\\d+)$", "i");
var META = self.location.origin + "/__reading/meta";
var queue = Promise.resolve();

function enqueue(job) {
  queue = queue.then(job).catch(function () {});
  return queue;
}

function isImage(u) { return IMAGE_PATH.test(new URL(u).pathname); }
function isEvents(u) { return new URL(u).pathname === "/dates/events"; }
function kindOf(u) { return isImage(u) ? "image" : isEvents(u) ? "events" : "page"; }
function isReadingPage(path) { return path === "/entries" || path === "/dates" || ENTRY_PATH.test(path); }
function pageKey(url) { return self.location.origin + url.pathname; }

function purgeReading() {
  return enqueue(function () { return caches.delete(READ_CACHE); });
}

// make the cache belong to this account, emptying it first when it belonged to another
function adopt(cache, acct) {
  return cache.match(META).then(function (m) {
    if (m && m.headers.get("x-account") === acct) return;
    return cache.keys().then(function (ks) {
      return Promise.all(ks.map(function (k) { return cache.delete(k); }));
    }).then(function () {
      return cache.put(META, new Response("", { headers: { "x-account": acct } }));
    });
  });
}

// newest are last (a put after a delete): the oldest of one kind go first
function trim(cache, kind, max) {
  return cache.keys().then(function (ks) {
    var mine = ks.filter(function (k) { return k.url !== META && kindOf(k.url) === kind; });
    return Promise.all(mine.slice(0, Math.max(0, mine.length - max)).map(function (k) { return cache.delete(k); }));
  });
}

function keep(key, res, kind) {
  return caches.open(READ_CACHE).then(function (cache) {
    return cache.match(META).then(function (m) {
      if (!m) return; // images only join a cache that a page already created for an account
      return cache.delete(key).then(function () { return cache.put(key, res); }).then(function () {
        return trim(cache, kind, kind === "image" ? READ_IMAGES_MAX
          : kind === "events" ? READ_EVENTS_MAX : READ_PAGES_MAX);
      });
    });
  });
}

// every navigation response passes here: the goodbye page empties the cache; a private page
// (it carries the account header) re-partitions it, and a reading page is stored
function noteNavigation(url, res) {
  try {
    if (res.headers.get(PURGE_HEADER)) { purgeReading(); return; }
    if (res.type !== "basic" || res.redirected) return;
    if (res.status === 404 || res.status === 410) {
      if (isReadingPage(url.pathname)) {
        var gone = pageKey(url);
        enqueue(function () { return caches.open(READ_CACHE).then(function (c) { return c.delete(gone); }); });
      }
      return;
    }
    var acct = res.headers.get(ACCOUNT_HEADER);
    var ct = res.headers.get("Content-Type") || "";
    if (res.status !== 200 || !acct || ct.indexOf("text/html") !== 0) return;
    // /dates is one shell whatever its query (the page reads view and day from the address)
    var store = isReadingPage(url.pathname) && (url.search === "" || url.pathname === "/dates") ? res.clone() : null;
    var key = pageKey(url);
    enqueue(function () {
      return caches.open(READ_CACHE).then(function (cache) {
        return adopt(cache, acct).then(function () { return store ? keep(key, store, "page") : null; });
      });
    });
  } catch (e) { /* the page must load regardless */ }
}

// The page tells the worker which items the owner just deleted: their saved entry pages go, and
// the saved library list and Dates page (they still show them) are dropped until the next online visit stores it.
self.addEventListener("message", function (event) {
  var ids = event.data && Array.isArray(event.data.forget) ? event.data.forget : null;
  if (!ids) return;
  var paths = ["/entries", "/dates"].concat(ids.filter(function (id) {
    return typeof id === "string" && new RegExp("^" + UUID + "$", "i").test(id);
  }).map(function (id) { return "/entries/" + id; }));
  event.waitUntil(enqueue(function () {
    return caches.open(READ_CACHE).then(function (c) {
      // the saved calendar events still list the deleted items: they go, the shell stays
      return c.keys().then(function (ks) {
        return Promise.all(ks.filter(function (k) { return isEvents(k.url); })
          .map(function (k) { return c.delete(k); }));
      }).then(function () {
        return Promise.all(paths.map(function (p) { return c.delete(self.location.origin + p); }));
      });
    });
  }));
});

function savedHtml(res, marks) {
  return res.text().then(function (html) {
    marks.forEach(function (m) { html = html.replace(m[0], m[1]); });
    var h = new Headers(res.headers); // the body is already decoded
    ["content-length", "content-encoding", "transfer-encoding"].forEach(function (n) { h.delete(n); });
    h.set("Cache-Control", "no-store");
    return new Response(html, { status: 200, headers: h });
  });
}

// the saved copy for a failed navigation, or null: the entry page whatever its query (only the
// list pane beside it could differ), the list only when it is the plain list
function savedPage(url) {
  var ok = ENTRY_PATH.test(url.pathname) ||
    (url.pathname === "/entries" && url.search === "") || url.pathname === "/dates";
  if (!ok) return Promise.resolve(null);
  return caches.open(READ_CACHE).then(function (c) { return c.match(pageKey(url)); }).then(function (r) {
    return r ? savedHtml(r, [["data-saved-note hidden", "data-saved-note"],
                             ['<body class="', '<body class="is-saved ']]) : null;
  }).catch(function () { return null; });
}

// the offline page, with a link to the saved library when this account has one
function offlineShell() {
  return caches.open(CACHE).then(function (c) { return c.match(OFFLINE); }).then(function (r) {
    if (!r) return Response.error();
    return caches.open(READ_CACHE).then(function (rc) { return rc.match(pageKey(new URL("/entries", self.location.origin))); })
      .then(function (lib) {
        return lib ? savedHtml(r, [["data-saved-link hidden", "data-saved-link"]]) : r;
      }).catch(function () { return r; });
  });
}

// frames and photos: from the saved copy when there is one; stored only when a reading page asked
function imageResponse(req, url) {
  var key = pageKey(url);
  return caches.open(READ_CACHE).then(function (c) { return c.match(key); }).catch(function () { return null; })
    .then(function (hit) {
      if (hit) return hit;
      return fetch(req).then(function (res) {
        try {
          var ref = req.referrer ? new URL(req.referrer) : null;
          if (res.status === 200 && res.type === "basic" && !res.redirected && ref &&
              ref.origin === self.location.origin && isReadingPage(ref.pathname)) {
            var copy = res.clone();
            enqueue(function () { return keep(key, copy, "image"); });
          }
        } catch (e) { /* ignore */ }
        return res;
      });
    });
}

// The calendar's events for one month. A saved answer for the same request (same month, this
// account) is returned at once and refreshed behind it, so the calendar paints without waiting for
// the network; when the fresh answer differs the page is told (message `events`) and redraws.
// Without a saved answer, or with no network, the old rules hold: network first, saved copy as the
// offline fallback. The read waits for the queue, so a page's account change (noteNavigation) has
// re-partitioned the cache before any saved answer is looked at.
function eventsResponse(event, req, url) {
  var key = pageKey(url) + url.search;
  function load(before) {
    return fetch(req).then(function (res) {
      try {
        if (res.status === 200 && res.type === "basic" && !res.redirected && res.headers.get(ACCOUNT_HEADER)) {
          var copy = res.clone();
          var acct = res.headers.get(ACCOUNT_HEADER);
          enqueue(function () {
            return caches.open(READ_CACHE).then(function (c) {
              return adopt(c, acct).then(function () { return keep(key, copy, "events"); });
            });
          });
          if (before !== undefined) {
            res.clone().text().then(function (now) {
              if (now === before || !self.clients) return;
              return self.clients.matchAll({ type: "window" }).then(function (all) {
                all.forEach(function (c) { c.postMessage({ events: url.search }); });
              });
            }).catch(function () {});
          }
        }
      } catch (e) { /* ignore */ }
      return res;
    });
  }
  return enqueue(function () {
    return caches.open(READ_CACHE).then(function (c) { return c.match(key); });
  }).then(function (hit) {
    if (!hit) return load();
    return hit.clone().text().then(function (before) {
      var again = load(before).catch(function () {}); // offline: the saved answer stands
      if (event && event.waitUntil) event.waitUntil(again);
      return hit;
    });
  });
}

function navigate(event, req, url) {
  // logging out: the saved copies go before anything else, even when the sign-out cannot be reached
  var first = url.pathname.indexOf("/oauth2/sign_out") === 0 ? purgeReading() : Promise.resolve();
  return first.then(function () { return event.preloadResponse; }).then(function (pre) {
    return pre || fetch(req);
  }).then(function (res) {
    noteNavigation(url, res);
    return res;
  }, function () {
    if (url.pathname === "/share") { // offline share: queue it
      return caches.open(CACHE).then(function (c) { return c.match("/share"); }).then(function (r) {
        return r || Response.error();
      });
    }
    return savedPage(url).then(function (r) { return r || offlineShell(); });
  });
}

function cacheable(url) {
  // versioned static files only (their URL changes with their content)
  return url.origin === self.location.origin && url.pathname.indexOf("/static/") === 0 &&
    url.searchParams.has("v");
}

self.addEventListener("fetch", function (event) {
  var req = event.request;
  var url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  if (req.method === "POST" && req.mode === "navigate" && url.pathname === "/account/delete") {
    // the goodbye response (account deleted) empties the saved copies before the page shows
    event.respondWith(fetch(req).then(function (res) {
      if (!res.headers.get(PURGE_HEADER)) return res;
      return purgeReading().then(function () { return res; });
    }));
    return;
  }
  if (req.method !== "GET") return;
  // Ask (chat pages, streamed answers) is never cached; only the offline page may answer for it.
  if (url.pathname === "/ask" || url.pathname.indexOf("/ask/") === 0) {
    if (req.mode !== "navigate") return;
    // the re-attach stream of a running answer: not even an offline page, never any cache
    if (/\/stream$/.test(url.pathname)) return;
  }

  if (req.mode === "navigate") {
    event.respondWith(navigate(event, req, url));
    return;
  }

  // A main tab's page fetched by the app shell (shell.js) instead of navigated to: the same
  // network answer, and the same bookkeeping, so the saved library and calendar stay fresh when
  // the owner only ever switches tabs. No offline fallback here: the shell then falls back to a
  // real navigation, which gets the saved copy or the offline page.
  if (req.headers.get("X-Reeldex-Shell")) {
    event.respondWith(fetch(req).then(function (res) { noteNavigation(url, res); return res; }));
    return;
  }

  if (url.pathname === "/dates/events") { event.respondWith(eventsResponse(event, req, url)); return; }

  if (IMAGE_PATH.test(url.pathname)) { event.respondWith(imageResponse(req, url)); return; }

  if (url.pathname === TILES) { event.respondWith(tileResponse(req)); return; }

  var precached = PRECACHE.indexOf(url.pathname + url.search) >= 0;
  if (!cacheable(url) && !precached) return; // everything else: the browser's own network path
  event.respondWith(
    caches.open(CACHE).then(function (cache) {
      return cache.match(req).then(function (hit) {
        if (hit) return hit;
        return fetch(req).then(function (res) {
          if (res.ok && res.type === "basic" && !res.redirected) cache.put(req, res.clone());
          return res;
        });
      });
    })
  );
});
