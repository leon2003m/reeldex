/* Share target + offline send queue. Vanilla JS, no inline code (CSP).
 *
 * A shared link is first written to IndexedDB, then sent. It leaves the queue ONLY after the
 * server confirmed the capture: a real 200 JSON response {ok: true}. A redirect to the login page
 * (fetch with redirect "manual" gives an opaque redirect), an HTML page, a 5xx, or no network all
 * count as "not confirmed" and the item stays queued. A 422 means the server understood the item
 * and refuses it: it is kept and marked rejected. The Retry button sends it again (a fix on the
 * server can make it pass), and a later confirmed share of the same link removes it.
 * Retried when any page opens, when the connection returns and when the tab becomes visible.
 * The server capture is idempotent, so a retry never creates a second job.
 *
 * A note typed after sharing is its own queue item {url, note}: delivering it saves the link too
 * (a no-op when the link item already went through) and adds the note below an existing one. It
 * needs no coordination with the link item, so neither can delay or drop the other, and a note is
 * never lost to a link that is already being sent. The server does not add the same last line
 * twice, so a retry after a lost response is harmless. */
(function () {
  "use strict";
  var DB = "reeldex-share", STORE = "queue", SEND_TIMEOUT = 20000;
  var URL_RE = /https?:\/\/[^\s<>"']+/i;

  function extractUrl() {
    for (var i = 0; i < arguments.length; i++) {
      var m = typeof arguments[i] === "string" && arguments[i].slice(0, 4000).match(URL_RE);
      if (m) return m[0].replace(/[.,);\]]+$/, "");
    }
    return null;
  }

  // ---- IndexedDB (every call resolves; failures reject and are handled by the caller) ----
  function open() {
    return new Promise(function (resolve, reject) {
      if (!window.indexedDB) return reject(new Error("no indexedDB"));
      var req = indexedDB.open(DB, 1);
      req.onupgradeneeded = function () { req.result.createObjectStore(STORE, { keyPath: "id" }); };
      req.onsuccess = function () { resolve(req.result); };
      req.onerror = function () { reject(req.error); };
    });
  }
  function tx(mode, fn) {
    return open().then(function (db) {
      return new Promise(function (resolve, reject) {
        var t = db.transaction(STORE, mode), out = fn(t.objectStore(STORE));
        t.oncomplete = function () { db.close(); resolve(out && out.result); };
        t.onerror = t.onabort = function () { db.close(); reject(t.error); };
      });
    });
  }
  function all() { return tx("readonly", function (s) { return s.getAll(); }).then(function (r) { return (r || []).sort(function (a, b) { return a.t - b.t; }); }); }
  function put(item) { return tx("readwrite", function (s) { return s.put(item); }); }
  function del(id) { return tx("readwrite", function (s) { return s.delete(id); }); }
  /* The link is saved: older link items for it (rejected or still waiting) are done. Its notes stay,
   * they are sent on their own; a rejected one gets a new try on the next flush. */
  function dropLinks(url) {
    return all().then(function (items) {
      return Promise.all(items.filter(function (o) { return o.url === url; }).map(function (o) {
        if (!o.note) return del(o.id);
        if (o.rejected) { delete o.rejected; return put(o); }
      }));
    }).catch(function () {});
  }

  // ---- sending ----
  function send(item) {
    var body = JSON.stringify({ title: item.title || "", text: item.text || "", url: item.url || "", note: item.note || "" });
    // A stalled request must end: while it hangs, the flush (and its lock) blocks every retry.
    var ctl = window.AbortController ? new AbortController() : null;
    var timer = ctl && setTimeout(function () { ctl.abort(); }, SEND_TIMEOUT);
    return fetch("/share/capture", {
      method: "POST", credentials: "same-origin", redirect: "manual", cache: "no-store", signal: ctl ? ctl.signal : undefined,
      headers: { "Content-Type": "application/json", "Accept": "application/json" }, body: body
    }).then(function (res) {
      clearTimeout(timer);
      var json = /^application\/json/i.test(res.headers.get("content-type") || "");
      if (res.type !== "basic" || !json) return { s: "unconfirmed" };
      return res.json().then(function (d) {
        if (res.status === 200 && d && d.ok === true && (d.status === "saved" || d.status === "duplicate")) return { s: "confirmed", status: d.status, path: d.path };
        if (res.status === 422 && d && d.status === "invalid") return { s: "rejected" };
        return { s: "unconfirmed" };
      });
    }).catch(function () { clearTimeout(timer); return { s: "unconfirmed" }; });
  }

  function newId() {
    if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
    return String(Date.now()) + "-" + Math.random().toString(16).slice(2);
  }

  var flushing = false, delivered = false;
  /* force (the Retry button): also when a flush seems busy. A page frozen in the background can hold
   * the lock forever, so force takes it over; a second send of a link is harmless (duplicate). */
  function flushQueue(force) {
    force = force === true;
    if (flushing && !force) return Promise.resolve();
    flushing = true;
    var run = function () {
      return all().then(function (items) {
        return items.reduce(function (p, it) {
          return p.then(function () {
            if (it.rejected && !force) return;
            return send(it).then(function (r) {
              if (r.s === "confirmed") { delivered = true; return del(it.id).then(function () { return dropLinks(it.url); }); }
              if (r.s === "rejected") { it.rejected = true; return put(it); }
            });
          });
        }, Promise.resolve());
      });
    };
    var p = (navigator.locks && navigator.locks.request)
      ? navigator.locks.request("reeldex-share-flush", force ? { steal: true } : { ifAvailable: true }, function (lock) { return lock ? run() : null; })
      : run();
    return Promise.resolve(p).catch(function () {}).then(function () {
      flushing = false; renderChip();
      if (delivered) { delivered = false; document.dispatchEvent(new Event("listrefresh")); } // the new post shows up in the list
    });
  }

  /* Save a shared item: durable first, then try now. Resolves to
   * "saved" | "duplicate" | "failed" (permanent) | "queued" (kept, will be retried). */
  var lastPath = "";
  var NOTE_MAX = 2000;
  /* The owner's typed note for a link: durable first, then try now.
   * Resolves to "saved" | "queued" (kept, will be sent) | "failed" (not kept anywhere). */
  function submitNote(url, text) {
    text = String(text || "").trim().slice(0, NOTE_MAX);
    if (!url || !text) return Promise.resolve("empty");
    var item = { id: newId(), t: Date.now(), url: url, title: "", text: "", note: text };
    return put(item).then(function () { return true; }, function () { return false; }).then(function (ok) {
      return send(item).then(function (r) {
        if (r.s === "confirmed") return (ok ? del(item.id).catch(function () {}) : null).then(function () { renderChip(); return "saved"; });
        if (r.s === "rejected") return (ok ? del(item.id).catch(function () {}) : null).then(function () { renderChip(); return "failed"; });
        renderChip();
        return ok ? "queued" : "failed";
      });
    });
  }
  function submit(raw) {
    var item = { id: newId(), t: Date.now(), url: extractUrl(raw.url, raw.text, raw.title), title: "", text: "" };
    if (!item.url) return Promise.resolve("nolink");
    var stored = put(item).then(function () { return true; }, function () { return false; });
    return stored.then(function (ok) {
      return send(item).then(function (r) {
        if (r.s === "confirmed") {
          lastPath = typeof r.path === "string" && /^\/sources\/[0-9a-f-]+$/.test(r.path) ? r.path : "";
          return (ok ? del(item.id).catch(function () {}) : null).then(function () { return dropLinks(item.url); })
            .then(function () { flushQueue(); renderChip(); return r.status; });
        }
        if (r.s === "rejected") return (ok ? del(item.id).catch(function () {}) : null).then(function () { renderChip(); return "failed"; });
        renderChip();
        return ok ? "queued" : "failed";
      });
    });
  }

  // ---- unobtrusive "waiting to send" chip (markup is in base.html) ----
  var chip = document.querySelector("[data-sq]");

  // A link that is still waiting on this device shows on the Sources list as a greyed placeholder at
  // the top, where the saved post will appear (newest first, first page, no filter). A rejected one
  // shows the failure instead. app.js drops these on every refresh and listswap puts them back.
  function renderLocal(links, items) {
    var body = document.getElementById("list-body"), list = body && body.closest(".list");
    if (!body || !list || list.getAttribute("data-select-kind") !== "sources") return;
    Array.prototype.forEach.call(body.querySelectorAll("[data-local]"), function (n) { n.parentNode.removeChild(n); });
    var qs = new URLSearchParams(location.search);
    if (qs.get("q") || qs.get("platform") || qs.get("status") || qs.get("sort") === "oldest" || (qs.get("page") || "1") !== "1") return;
    var q = document.querySelector("form[data-live-list] input[name=q]");
    if (q && q.value) return;
    links.slice().reverse().forEach(function (it) {
      var bad = items.some(function (o) { return o.url === it.url && o.rejected; });
      var row = document.createElement("div"), a = document.createElement("div"), lead = document.createElement("span"),
        txt = document.createElement("span"), name = document.createElement("span"), meta = document.createElement("span");
      row.className = "src-item " + (bad ? "is-failed" : "is-pending");
      row.setAttribute("data-local", "");
      a.className = "row src";
      lead.className = "lead vert stripes"; lead.setAttribute("aria-hidden", "true");
      txt.className = "txt"; name.className = "name"; meta.className = "meta";
      name.textContent = it.url;
      meta.textContent = bad ? chip.dataset.tRejected : chip.dataset.tWaiting;
      if (bad) meta.className += " st failed";
      txt.appendChild(name); txt.appendChild(meta);
      a.appendChild(lead); a.appendChild(txt); row.appendChild(a);
      body.insertBefore(row, body.firstChild);
    });
  }
  document.addEventListener("listswap", function () { renderChip(); });
  function renderChip() {
    if (!chip) return;
    all().then(function (items) {
      var btn = chip.querySelector("[data-sq-toggle]"), panel = chip.querySelector("[data-sq-panel]");
      var seen = {}, links = items.filter(function (it) { return seen[it.url] ? false : (seen[it.url] = true); });
      chip.hidden = links.length === 0;
      renderLocal(links, items);
      btn.textContent = links.length + " " + chip.dataset.tWaiting;
      panel.textContent = "";
      links.forEach(function (it) {
        it = items.filter(function (o) { return o.url === it.url && o.rejected; })[0] || it;
        var row = document.createElement("div"), label = document.createElement("span"), rm = document.createElement("button");
        row.className = "sq-item";
        label.textContent = it.url;
        label.title = it.url;
        if (it.rejected) { var e = document.createElement("em"); e.textContent = " (" + chip.dataset.tRejected + ")"; label.appendChild(e); }
        rm.type = "button";
        rm.textContent = chip.dataset.tRemove;
        rm.addEventListener("click", function () {
          // Removing a link removes everything waiting for it, notes included.
          Promise.all(items.filter(function (o) { return o.url === it.url; }).map(function (o) { return del(o.id); })).then(renderChip, renderChip);
        });
        row.appendChild(label); row.appendChild(rm);
        panel.appendChild(row);
      });
      var retry = document.createElement("button");
      retry.type = "button"; retry.className = "sq-retry"; retry.textContent = chip.dataset.tRetry;
      retry.addEventListener("click", function () { retry.disabled = true; flushQueue(true); });
      if (items.length) panel.appendChild(retry);
      if (!items.length) panel.hidden = true;
    }).catch(function () { chip.hidden = true; });
  }
  // On the Ask page the composer fills the bottom edge: the chip sits just above its top, so it never
  // covers the send button. The composer grows with the text and the filters, so this follows it.
  var composer = chip && document.querySelector(".ask-composer");
  function liftChip() {
    var top = Infinity;
    Array.prototype.forEach.call(composer.children, function (n) {
      var r = n.getBoundingClientRect();
      if (r.height) top = Math.min(top, r.top);
    });
    chip.style.bottom = top === Infinity ? "" : Math.max(12, window.innerHeight - top + 8) + "px";
  }
  if (composer) {
    liftChip();
    window.addEventListener("resize", liftChip);
    if (window.ResizeObserver) new ResizeObserver(liftChip).observe(composer);
  }
  if (chip) chip.querySelector("[data-sq-toggle]").addEventListener("click", function () {
    var p = chip.querySelector("[data-sq-panel]");
    p.hidden = !p.hidden;
  });

  window.reeldexShare = { extractUrl: extractUrl, submit: submit, submitNote: submitNote, flush: flushQueue, all: all };

  // ---- the share screen itself ----
  var page = document.querySelector("[data-share-page]");
  function show(kind) {
    var d = page.dataset;
    page.querySelector("[data-share-h]").textContent = d["t" + kind] || "";
    page.querySelector("[data-share-d]").textContent = d["tD" + kind] || "";
  }
  function wireNote(f, url) {
    var ta = f.querySelector("[data-share-note-text]"), st = f.querySelector("[data-share-note-status]"), busy = false;
    f.addEventListener("submit", function (e) {
      e.preventDefault();
      var text = ta.value.trim();
      if (!text || busy) return;
      busy = true;
      st.textContent = "";
      submitNote(url, text).then(function (r) {
        busy = false;
        if (r === "saved" || r === "queued") ta.value = ""; // kept elsewhere; a failed one stays in the field
        st.textContent = { saved: page.dataset.tNoteSaved, queued: page.dataset.tNoteQueued }[r] || page.dataset.tNoteFailed;
      });
    });
  }
  if (page) {
    var u = page.dataset.url, params = new URLSearchParams(location.search);
    if (!u) u = extractUrl(params.get("url"), params.get("text"), params.get("title"));
    var form = page.querySelector("[data-share-form]");
    var noteForm = page.querySelector("[data-share-note]");
    if (noteForm && u) wireNote(noteForm, u);
    if (!page.dataset.state && u) {
      var urlEl = page.querySelector("[data-share-url]");
      urlEl.textContent = u; urlEl.hidden = false;
      if (form) form.hidden = true;
      show("Saving");
      if (noteForm) noteForm.hidden = false;
      submit({ url: u }).then(function (r) {
        if (noteForm && r === "failed") noteForm.hidden = true;
        show({ saved: "Saved", duplicate: "Duplicate", failed: "Failed", queued: "Queued" }[r] || "Failed");
        var open_ = page.querySelector("[data-share-open]");
        if (open_ && lastPath && (r === "saved" || r === "duplicate")) { open_.href = lastPath; open_.hidden = false; }
      });
    } else if (!page.dataset.state && !u) {
      show("Nolink");
    }
  } else {
    // Any other page: the app was opened, try what is waiting.
    flushQueue();
  }
  if (page) flushQueue(); // other waiting items, after this one is in
  window.addEventListener("online", flushQueue);
  document.addEventListener("visibilitychange", function () { if (!document.hidden) flushQueue(); });
  renderChip();
})();
