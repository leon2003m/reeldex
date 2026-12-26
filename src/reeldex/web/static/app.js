// Progressive enhancement for the server-rendered pages. Everything works without this file
// except menus, live filtering and the map. The server returns ready-made, autoescaped HTML
// fragments; this script never builds markup from data, it only inserts the fragment.
(function () {
  "use strict";
  var MIN_CHARS = 2; // keep in sync with LIVE_MIN_CHARS in app.py
  var DELAY_MS = 220;
  var doc = document;

  function $(sel, root) { return (root || doc).querySelector(sel); }
  function $$(sel, root) { return Array.prototype.slice.call((root || doc).querySelectorAll(sel)); }
  function isTyping(el) {
    return el && (el.tagName === "INPUT" || el.tagName === "TEXTAREA" || el.tagName === "SELECT" || el.isContentEditable);
  }

  // iOS Safari only applies :active (press feedback in the CSS) when some touch listener exists.
  doc.addEventListener("touchstart", function () {}, { passive: true });

  // ---- shortcut hint: Cmd K on macOS, Ctrl K elsewhere -----------------------------------
  var isMac = /Mac|iPhone|iPad/.test(navigator.platform || "");
  if (!isMac) $$("[data-kbd]").forEach(function (k) { k.textContent = "Ctrl K"; });

  doc.addEventListener("keydown", function (ev) {
    var mod = (ev.metaKey || ev.ctrlKey) && !ev.altKey && ev.key.toLowerCase() === "k";
    var slash = ev.key === "/" && !ev.metaKey && !ev.ctrlKey && !isTyping(ev.target);
    if (!mod && !slash) return;
    ev.preventDefault();
    var box = $("form[data-live-search] input[type=search]");
    if (box) { box.focus(); box.select(); } else { location.href = "/search"; }
  });

  // ---- account popover (desktop) and sheet (phone) ---------------------------------------
  var pop = $("#acct-pop"), sheet = $("#acct-sheet"), backdrop = $(".sheet-backdrop");
  var popBtn = $(".acct-btn"), opener = null;

  function focusables(root) {
    return $$("a[href], button:not([disabled]), [tabindex]:not([tabindex='-1'])", root)
      .filter(function (e) { return e.offsetParent !== null; });
  }
  function openPop() {
    if (!pop) return;
    pop.classList.add("open");
    popBtn.setAttribute("aria-expanded", "true");
    var f = focusables(pop)[0];
    if (f) f.focus();
  }
  function closePop(refocus) {
    if (!pop || !pop.classList.contains("open")) return;
    pop.classList.remove("open");
    popBtn.setAttribute("aria-expanded", "false");
    if (refocus) popBtn.focus();
  }
  function openSheet(btn) {
    if (!sheet) return;
    opener = btn;
    sheet.style.transform = "";
    sheet.classList.add("open");
    backdrop.classList.add("open");
    var f = focusables(sheet)[0];
    if (f) f.focus();
  }
  function closeSheet(refocus) {
    if (!sheet || !sheet.classList.contains("open")) return;
    sheet.style.transform = "";
    sheet.classList.remove("open");
    backdrop.classList.remove("open");
    if (refocus && opener) opener.focus();
  }
  doc.addEventListener("click", function (ev) {
    var o = ev.target.closest("[data-acct-open]");
    if (o) {
      if (o.getAttribute("data-acct-open") === "pop") {
        if (pop.classList.contains("open")) closePop(true); else openPop();
      } else {
        openSheet(o);
      }
      return;
    }
    if (ev.target.closest("[data-acct-close]")) { closeSheet(true); return; }
    if (pop && !ev.target.closest("#acct-pop")) closePop(false);
    if (ev.target.closest(".menu-item:not([data-avatar-pick]):not([data-avatar-remove]), .sheet-logout")) { closePop(false); closeSheet(false); }
    // small menus (<details class="menu">) close on an outside click
    $$("details.menu[open]").forEach(function (d) { if (!d.contains(ev.target)) d.removeAttribute("open"); });
  });
  doc.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape") {
      closePop(true); closeSheet(true);
      $$("details.menu[open]").forEach(function (d) { d.removeAttribute("open"); d.querySelector("summary").focus(); });
    } else if (ev.key === "Tab" && sheet && sheet.classList.contains("open")) {
      var f = focusables(sheet);
      if (!f.length) return;
      var first = f[0], last = f[f.length - 1];
      if (ev.shiftKey && doc.activeElement === first) { ev.preventDefault(); last.focus(); }
      else if (!ev.shiftKey && doc.activeElement === last) { ev.preventDefault(); first.focus(); }
    }
  });
  // swipe the sheet down to close it
  if (sheet) {
    var y0 = null, dy = 0;
    sheet.addEventListener("touchstart", function (ev) {
      if (sheet.scrollTop > 0) return;
      y0 = ev.touches[0].clientY; dy = 0;
    }, { passive: true });
    sheet.addEventListener("touchmove", function (ev) {
      if (y0 === null) return;
      dy = Math.max(0, ev.touches[0].clientY - y0);
      sheet.style.transition = "none";
      sheet.style.transform = "translateY(" + dy + "px)";
    }, { passive: true });
    sheet.addEventListener("touchend", function () {
      if (y0 === null) return;
      y0 = null;
      sheet.style.transition = "";
      if (dy > 80) closeSheet(true); else sheet.style.transform = "";
    });
  }

  // ---- appearance radiogroups: roving tabindex + arrow keys -------------------------------
  function syncRadios() {
    $$("[role=radiogroup] [role=radio]").forEach(function (b) {
      b.tabIndex = b.getAttribute("aria-checked") === "true" ? 0 : -1;
    });
  }
  syncRadios();
  doc.documentElement.addEventListener("themechange", syncRadios);
  doc.addEventListener("keydown", function (ev) {
    var b = ev.target.closest && ev.target.closest("[role=radio]");
    if (!b || ["ArrowRight", "ArrowDown", "ArrowLeft", "ArrowUp"].indexOf(ev.key) < 0) return;
    var group = $$("[role=radio]", b.parentNode);
    var i = group.indexOf(b) + (ev.key === "ArrowRight" || ev.key === "ArrowDown" ? 1 : -1);
    var next = group[(i + group.length) % group.length];
    ev.preventDefault();
    next.focus();
    next.click();
  });

  // ---- late content: swapped lists settle in, images that are still loading fade in ------------
  function settle(el) {
    el.classList.remove("settle");
    void el.offsetWidth; // restart the animation if the previous one is still running
    el.classList.add("settle");
    el.addEventListener("animationend", function done() { el.classList.remove("settle"); el.removeEventListener("animationend", done); });
  }
  function fadeImages(root) {
    $$("img.lead, img.hero, .photo img, .pop-photo, .mc-photo", root).forEach(function (img) {
      if (img.complete) return; // cached or already loaded: show it at once, no flash
      img.classList.add("img-wait");
      var show = function () { img.classList.remove("img-wait"); };
      img.addEventListener("load", show, { once: true });
      img.addEventListener("error", show, { once: true });
    });
  }
  fadeImages(doc);
  doc.addEventListener("listswap", function () { fadeImages(doc.getElementById("list-body") || doc); });

  // ---- panes: what belongs to one tab's page is set up per pane (boot.js reeldexPane, shell.js) ----
  var Pane = window.reeldexPane || {
    define: function (fn) { fn(doc.querySelector(".panes") || doc); },
    isActive: function () { return true; },
    current: function () { return doc.querySelector(".panes"); },
  };
  var firstPane = Pane.current();
  var STALE_MS = 15000; // a list pane shown again after this long asks the server for news

  // ---- keep the selected list row in view (scrollTop maths, no scrollIntoView) ----------
  function revealSelected(box) {
    var el = box && box.querySelector("[aria-current]");
    if (!el || box.scrollHeight <= box.clientHeight) return;
    var b = box.getBoundingClientRect(), r = el.getBoundingClientRect();
    if (r.top < b.top || r.bottom > b.bottom) box.scrollTop += r.top - b.top - (b.height - r.height) / 2;
  }
  Pane.define(function (pane) {
    revealSelected($("#list-body", pane));
    if (pane !== firstPane) fadeImages(pane); // a pane the shell brought in (the first page did it above)
  });

  // ---- in-place refresh: a row that finished processing turns into its real card where it stands ----
  // Rows are matched by id (checkbox / link); equal ones are left alone (no flicker, selection kept),
  // changed ones are replaced and fade in, new ones settle in. Nothing else moves.
  function rowKey(n) {
    var pk = n.querySelector("[data-pick]");
    if (pk) return "p:" + pk.getAttribute("data-pick");
    return "o:" + n.outerHTML;
  }
  function same(a, b) { // late-image fade classes are ours, not a change
    var x = a.cloneNode(true);
    Array.prototype.forEach.call(x.querySelectorAll(".img-wait"), function (i) { i.classList.remove("img-wait"); });
    return x.outerHTML === b.outerHTML;
  }
  function mergeRows(body, html) {
    var t = document.createElement("template");
    t.innerHTML = html;
    var old = {}, seen = {}, prev = null;
    Array.prototype.slice.call(body.children).forEach(function (n) {
      if (n.hasAttribute("data-local")) body.removeChild(n); else old[rowKey(n)] = n;
    });
    Array.prototype.slice.call(t.content.children).forEach(function (n) {
      var k = rowKey(n), o = seen[k] ? null : old[k], use = n;
      if (o && same(o, n)) use = o;
      else if (o) {
        var was = o.querySelector("input[data-pick]"), now = n.querySelector("input[data-pick]");
        if (was && now && was.checked) now.checked = true;
        n.classList.add("resolve");
        body.insertBefore(n, o);
        body.removeChild(o);
      } else n.classList.add("arrive");
      seen[k] = true;
      var at = prev ? prev.nextSibling : body.firstChild;
      if (use !== at) body.insertBefore(use, at);
      prev = use;
    });
    Object.keys(old).forEach(function (k) { if (!seen[k] && old[k].parentNode === body) body.removeChild(old[k]); });
    Array.prototype.slice.call(body.querySelectorAll(".resolve, .arrive")).forEach(function (el) {
      el.addEventListener("animationend", function () { el.classList.remove("resolve", "arrive"); }, { once: true });
    });
  }

  // ---- live list filter: swap the server-rendered fragment into #list-body --------------
  Pane.define(function (pane) { $$("form[data-live-list]", pane).forEach(function (form) {
    var input = form.querySelector("input[name=q]");
    var body = $("#list-body", pane);
    if (!input || !body || typeof fetch !== "function") return;
    var timer = null, ctl = null, seq = 0;
    // data-native-submit (the phone pill): Enter goes to the real search page instead
    form.addEventListener("submit", function (ev) {
      if (form.hasAttribute("data-native-submit")) { clearTimeout(timer); seq++; return; }
      ev.preventDefault(); run();
    });
    input.addEventListener("input", function () { clearTimeout(timer); timer = setTimeout(run, DELAY_MS); });
    // progress.js asks for one refresh when the worker has finished (new entries appear without
    // a reload): same filter, same page, scroll position kept, only the first form answers
    // (a pane that is not on screen waits until it is shown again)
    if (form === $("form[data-live-list]", pane)) {
      doc.addEventListener("listrefresh", function () { if (Pane.isActive(pane)) run(true); });
      pane.addEventListener("reeldex:paneshown", function (ev) { if (ev.detail && ev.detail.stale > STALE_MS) run(true); });
    }
    function run(again) {
      clearTimeout(timer);
      if (ctl) ctl.abort();
      ctl = typeof AbortController === "function" ? new AbortController() : null;
      var mine = ++seq;
      var params = new URLSearchParams(new FormData(form));
      var page = new URLSearchParams(params);
      if (again === true) { var pg = new URLSearchParams(location.search).get("page"); if (pg) params.set("page", pg); }
      if (body.dataset.selected) params.set("sel", body.dataset.selected);
      if (again !== true) body.classList.add("loading");
      fetch(form.dataset.liveList + "?" + params.toString(), {
        credentials: "same-origin", headers: { Accept: "text/html" }, signal: ctl ? ctl.signal : undefined,
      })
        .then(function (r) { if (!r.ok) throw new Error("status " + r.status); return r.text(); })
        .then(function (html) {
          if (mine !== seq) return;
          body.classList.remove("loading");
          if (again === true) { mergeRows(body, html); doc.dispatchEvent(new Event("listswap")); return; }
          body.innerHTML = html;
          body.scrollTop = 0;
          revealSelected(body);
          settle(body);
          doc.dispatchEvent(new Event("listswap"));
          var qs = page.toString();
          if (Pane.isActive(pane)) history.replaceState(history.state, "", location.pathname + (qs ? "?" + qs : ""));
        })
        .catch(function (err) {
          if (mine !== seq || (err && err.name === "AbortError")) return;
          body.classList.remove("loading");
        });
    }
  }); });

  // ---- live search page ------------------------------------------------------------------
  // The filter selects belong to the search form (form="search-form"), so FormData has them too.
  var sform = $("form[data-live-search]");
  var results = $("#search-results");
  if (sform && results && typeof fetch === "function") {
    var sinput = sform.querySelector("input[name=q]");
    var st = null, sctl = null, sseq = 0;
    function searchParams(q) {
      var p = new URLSearchParams(new FormData(sform));
      p.set("q", q);
      Array.from(p.keys()).forEach(function (k) { if (!p.get(k)) p.delete(k); });
      return p;
    }
    sform.addEventListener("submit", function () { clearTimeout(st); sseq++; });
    sinput.addEventListener("input", function () {
      clearTimeout(st);
      var q = sinput.value.trim();
      if (q.length < MIN_CHARS) {
        sseq++;
        if (sctl) sctl.abort();
        results.classList.remove("loading");
        if (q.length === 0) { results.innerHTML = ""; history.replaceState(history.state, "", "/search"); }
        return;
      }
      st = setTimeout(function () { runSearch(q); }, DELAY_MS);
    });
    $$("select[data-facet][form=search-form]").forEach(function (sel) {
      sel.addEventListener("change", function () {
        var q = sinput.value.trim();
        if (q.length >= MIN_CHARS) { clearTimeout(st); runSearch(q); }
        else { var p = searchParams(q); p.delete("q"); history.replaceState(history.state, "", "/search" + (p.toString() ? "?" + p.toString() : "") ); }
      });
    });
    function runSearch(q) {
      if (sctl) sctl.abort();
      sctl = typeof AbortController === "function" ? new AbortController() : null;
      var mine = ++sseq;
      results.classList.add("loading");
      var qs = searchParams(q).toString();
      fetch("/search/fragment?" + qs, {
        credentials: "same-origin", headers: { Accept: "text/html" }, signal: sctl ? sctl.signal : undefined,
      })
        .then(function (r) { if (!r.ok) throw new Error("status " + r.status); return r.text(); })
        .then(function (html) {
          if (mine !== sseq) return;
          results.innerHTML = html;
          results.classList.remove("loading");
          settle(results);
          fadeImages(results);
          history.replaceState(history.state, "", "/search?" + qs);
        })
        .catch(function (err) {
          if (mine !== sseq || (err && err.name === "AbortError")) return;
          results.classList.remove("loading");
        });
    }
  }

  // ---- strings the page hands to scripts (rendered by the server in the UI language) ----------
  var MSG = {};
  try { MSG = JSON.parse(doc.body.getAttribute("data-msgs") || "{}"); } catch (e) { MSG = {}; }
  function msg(key, fallback) { return MSG[key] || fallback; }

  // ---- account menu helpers (inline message, JSON POST) ------------------------------------
  function showAcctMsg(text) {
    $$("[data-acct-msg]").forEach(function (b) { b.textContent = text || ""; b.hidden = !text; });
  }
  function postJSON(url, body) {
    return fetch(url, {
      method: "POST", body: body, credentials: "same-origin", headers: { Accept: "application/json" },
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (j) { return { ok: r.ok && j.ok, json: j }; });
    });
  }

  // ---- account: UI language (saved on the server, cookie set there; then re-render) -----------
  $$("form[data-lang-form]").forEach(function (form) {
    var sel = form.querySelector("select");
    if (!sel || typeof fetch !== "function") return;
    var current = sel.value;
    sel.addEventListener("change", function () {
      var wanted = sel.value;
      postJSON(form.getAttribute("action"), new URLSearchParams({ language: wanted })).then(function (res) {
        if (res.ok) { location.reload(); return; }
        sel.value = current;
        showAcctMsg(res.json.error || msg("lang_failed", "The language could not be saved."));
      }, function () { sel.value = current; showAcctMsg(msg("lang_failed", "The language could not be saved.")); });
    });
  });

  // ---- account: profile photo --------------------------------------------------------------
  var avInput = $("#avatar-input");
  function initialOf() {
    var n = $(".acct-name");
    return ((n && n.textContent.trim().charAt(0)) || "?").toUpperCase();
  }
  function setAvatarImages(urls) {
    // urls: {"64": ..., "256": ...} or {} for "no photo" (back to the initial)
    $$(".avatar").forEach(function (av) {
      var url = urls[av.classList.contains("a28") ? "64" : "256"];
      var img = av.querySelector("img");
      if (url) {
        if (!img) { av.textContent = ""; img = doc.createElement("img"); img.alt = ""; av.appendChild(img); }
        img.src = url;
      } else if (img) {
        av.textContent = initialOf();
      }
    });
    $$("[data-avatar-remove]").forEach(function (b) { b.hidden = !(urls["256"] || urls["64"]); });
  }
  if (avInput && typeof fetch === "function") {
    $$("[data-avatar-pick]").forEach(function (b) {
      b.addEventListener("click", function () { showAcctMsg(""); avInput.click(); });
    });
    avInput.addEventListener("change", function () {
      var file = avInput.files && avInput.files[0];
      avInput.value = "";
      if (!file) return;
      showAcctMsg("");
      var max = parseInt(avInput.getAttribute("data-max-bytes"), 10) || 0;
      if (max && file.size > max) { showAcctMsg(avInput.getAttribute("data-msg-too-large")); return; }
      var before = $$(".avatar").map(function (a) { return a.innerHTML; });
      var blob = URL.createObjectURL(file); // immediate preview (CSP allows blob: images)
      setAvatarImages({ "64": blob, "256": blob });
      var fd = new FormData();
      fd.append("photo", file);
      postJSON(avInput.getAttribute("data-upload-url"), fd).then(function (res) {
        if (res.ok) { setAvatarImages(res.json.urls || {}); }
        else {
          $$(".avatar").forEach(function (a, i) { a.innerHTML = before[i]; });
          showAcctMsg(res.json.error || msg("avatar_failed", "The photo could not be saved."));
        }
      }, function () {
        $$(".avatar").forEach(function (a, i) { a.innerHTML = before[i]; });
        showAcctMsg(msg("avatar_failed", "The photo could not be saved."));
      }).then(function () { URL.revokeObjectURL(blob); });
    });
    $$("[data-avatar-remove]").forEach(function (b) {
      b.addEventListener("click", function () {
        showAcctMsg("");
        postJSON(avInput.getAttribute("data-remove-url"), new FormData()).then(function (res) {
          if (res.ok) setAvatarImages({});
          else showAcctMsg(res.json.error || msg("avatar_failed", "The photo could not be saved."));
        }, function () { showAcctMsg(msg("avatar_failed", "The photo could not be saved.")); });
      });
    });
  }

  // ---- entry: pick a location by place name (the coordinate form works without this) -----------
  // Search as you type: debounced, the previous request aborted, stale answers ignored, 2+ chars.
  // A combobox: Arrow keys move through the hits, Enter picks, Escape closes. If the search
  // service is down it says so inside the list and the coordinate form below keeps working.
  $$("[data-loc]").forEach(function (box) {
    var wrap = $("[data-loc-search]", box), form = $("[data-loc-form]", box);
    if (!wrap || !form || typeof fetch !== "function") return;
    var input = $("[data-loc-q]", box), list = $("[data-loc-results]", box), status = $("[data-loc-status]", box);
    var spin = $("[data-loc-spin]", box), go = $("[data-loc-go]", box), combo = $("[data-loc-combo]", box);
    var DELAY = 250, MIN = 2;
    var seq = 0, timer = null, ctl = null, hits = [], active = -1, lastQ = "";
    wrap.hidden = false; // without JS the search stays hidden and only the coordinate form shows
    function t(name) { return box.getAttribute("data-t-" + name) || ""; }
    function open(on) {
      list.hidden = !on;
      input.setAttribute("aria-expanded", String(on));
      if (!on) { active = -1; input.removeAttribute("aria-activedescendant"); }
    }
    function busy(on) { spin.hidden = !on; combo.classList.toggle("busy", on); }
    function note(text, kind) { // a message row instead of hits (loading, empty, error)
      list.textContent = "";
      hits = [];
      var li = doc.createElement("li");
      li.className = "loc-msg" + (kind ? " " + kind : "");
      li.setAttribute("role", "presentation");
      li.textContent = text;
      if (kind === "err") {
        var b = doc.createElement("button");
        b.type = "button"; b.className = "loc-retry"; b.textContent = t("retry");
        b.addEventListener("click", function () { run(input.value.trim()); input.focus(); });
        li.appendChild(b);
      }
      list.appendChild(li);
      status.textContent = text;
      open(true);
      mark(-1);
    }
    function pick(hit) {
      form.elements.lat.value = String(hit.lat);
      form.elements.lon.value = String(hit.lon);
      form.elements.label.value = hit.label;
      box.classList.add("saving");
      form.submit();
    }
    function mark(i) {
      var items = $$("[role=option]", list);
      items.forEach(function (li, n) { li.setAttribute("aria-selected", String(n === i)); });
      active = i;
      if (i >= 0 && items[i]) {
        input.setAttribute("aria-activedescendant", items[i].id);
        if (items[i].scrollIntoView) items[i].scrollIntoView({ block: "nearest" });
      } else input.removeAttribute("aria-activedescendant");
    }
    function show(results) {
      list.textContent = "";
      hits = results;
      results.forEach(function (hit, n) {
        var li = doc.createElement("li"), name = doc.createElement("span"), rest = doc.createElement("span");
        var cut = hit.label.indexOf(", ");
        li.id = "loc-opt-" + n;
        li.className = "loc-hit";
        li.setAttribute("role", "option");
        li.setAttribute("aria-selected", "false");
        // text only: a place name is untrusted data
        name.className = "loc-name"; name.textContent = cut > 0 ? hit.label.slice(0, cut) : hit.label;
        li.appendChild(name);
        if (cut > 0) { rest.className = "loc-rest"; rest.textContent = hit.label.slice(cut + 2); li.appendChild(rest); }
        li.addEventListener("click", function () { pick(hit); });
        li.addEventListener("mousemove", function () { if (active !== n) mark(n); });
        list.appendChild(li);
      });
      status.textContent = String(results.length);
      open(true);
      mark(-1);
    }
    function run(q) {
      clearTimeout(timer);
      if (ctl) { ctl.abort(); ctl = null; }
      var mine = ++seq; // answers of older requests are ignored
      if (q.length < MIN) {
        busy(false);
        list.textContent = ""; hits = []; status.textContent = "";
        open(false);
        return;
      }
      lastQ = q;
      busy(true);
      if (!hits.length) note(t("busy"), "busy");
      ctl = typeof AbortController === "function" ? new AbortController() : null;
      var opts = { credentials: "same-origin", headers: { Accept: "application/json" } };
      if (ctl) opts.signal = ctl.signal;
      fetch(box.getAttribute("data-search-url") + "?q=" + encodeURIComponent(q), opts)
        .then(function (r) { return r.json().catch(function () { return {}; }); })
        .then(function (j) {
          if (mine !== seq) return;
          busy(false);
          if (!j.ok) { note(t("down"), "err"); return; }
          var res = (j.results || []).filter(function (h) {
            return h && typeof h.label === "string" && isFinite(h.lat) && isFinite(h.lon);
          });
          if (res.length) show(res); else note(t("none"), "empty");
        }, function (e) {
          if (mine !== seq || (e && e.name === "AbortError")) return;
          busy(false);
          note(t("down"), "err");
        });
    }
    function later() {
      clearTimeout(timer);
      var q = input.value.trim();
      if (q === lastQ && !list.hidden) return;
      if (q.length < MIN) { run(q); return; }
      timer = setTimeout(function () { run(q); }, DELAY);
    }
    input.addEventListener("input", later);
    input.addEventListener("focus", function () { if (hits.length) open(true); });
    input.addEventListener("keydown", function (ev) {
      if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
        if (!hits.length) return;
        ev.preventDefault();
        open(true);
        var n = hits.length, next = ev.key === "ArrowDown" ? active + 1 : active - 1;
        mark(next >= n ? 0 : next < 0 ? n - 1 : next);
      } else if (ev.key === "Enter") {
        ev.preventDefault();
        if (active >= 0 && hits[active]) pick(hits[active]);
        else run(input.value.trim());
      } else if (ev.key === "Escape" && !list.hidden) {
        ev.preventDefault();
        ev.stopPropagation();
        open(false);
      }
    });
    // keep focus (and the soft keyboard) in the field while a hit is tapped or clicked
    list.addEventListener("mousedown", function (ev) { ev.preventDefault(); });
    go.addEventListener("click", function () { run(input.value.trim()); input.focus(); });
    doc.addEventListener("click", function (ev) { if (!combo.contains(ev.target)) open(false); });
    box.addEventListener("focusout", function (ev) {
      if (ev.relatedTarget && !combo.contains(ev.relatedTarget)) open(false);
    });
  });

  // ---- the owner's note: opening the editor puts the cursor at the end of the text ---------------
  $$(".note-edit").forEach(function (d) {
    d.addEventListener("toggle", function () {
      var ta = d.open && $("[data-note-body]", d);
      if (!ta) return;
      ta.focus();
      ta.setSelectionRange(ta.value.length, ta.value.length);
    });
  });

  // ---- entry: own photos (the plain forms work without this; it uploads on pick, one by one) ----
  $$("[data-photos]").forEach(function (box) {
    var form = $("[data-photo-form]", box), note = $("[data-photo-msg]", box);
    function fail(text) { note.textContent = text || ""; note.hidden = !text; }
    $$("[data-photo-delete]", box).forEach(function (f) {
      f.addEventListener("submit", function (ev) {
        if (!window.confirm(box.getAttribute("data-t-confirm"))) ev.preventDefault();
      });
    });
    if (!form || typeof fetch !== "function" || typeof FormData !== "function") return;
    var input = form.elements.photo, max = parseInt(box.getAttribute("data-max-bytes"), 10) || 0;
    input.multiple = true;
    input.addEventListener("change", function () {
      var files = Array.prototype.slice.call(input.files || []);
      input.value = "";
      if (!files.length) return;
      fail("");
      var label = $("label.btn", form), idle = label.textContent;
      form.classList.add("busy");
      label.textContent = box.getAttribute("data-t-busy");
      var problem = "", added = 0;
      files.reduce(function (chain, file) {
        return chain.then(function () {
          if (problem) return null;
          if (max && file.size > max) { problem = box.getAttribute("data-t-too-large"); return null; }
          var fd = new FormData();
          fd.append("photo", file);
          return postJSON(form.getAttribute("action"), fd).then(function (res) {
            if (res.ok) added += 1;
            else problem = res.json.error || msg("avatar_failed", "The photo could not be saved.");
          }, function () { problem = msg("avatar_failed", "The photo could not be saved."); });
        });
      }, Promise.resolve()).then(function () {
        if (added) { location.href = location.pathname + "#photos"; location.reload(); return; }
        form.classList.remove("busy");
        label.textContent = idle;
        fail(problem);
      });
    });
  });

  // ---- toast (polite live region) ---------------------------------------------------------
  var toastEl = $("#toast"), toastTimer = null;
  function toast(text, ms) {
    if (!toastEl) return;
    toastEl.textContent = text;
    toastEl.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { toastEl.classList.remove("show"); }, ms || 1800);
  }

  // ---- copy for Claude -----------------------------------------------------------------------
  // Only ever puts text on the clipboard. Nothing is sent to the server or to Claude.
  var fallback = $("#copy-fallback"), fallbackText = $("#copy-fallback-text"), fallbackFrom = null;
  function closeFallback(refocus) {
    if (!fallback || fallback.hidden) return;
    fallback.hidden = true;
    if (refocus && fallbackFrom && fallbackFrom.focus) fallbackFrom.focus();
  }
  // No async clipboard (plain http, old browser): try the legacy command through the visible text
  // field; if that fails too, leave the field open with the text selected for a manual copy.
  function legacyCopy(text, from) {
    if (!fallback || !fallbackText) return false;
    fallbackFrom = from;
    fallbackText.value = text;
    fallback.hidden = false;
    fallbackText.focus();
    fallbackText.select();
    fallbackText.setSelectionRange(0, text.length);
    var ok = false;
    try { ok = doc.execCommand("copy"); } catch (e) { ok = false; }
    if (ok) closeFallback(true);
    return ok;
  }
  function copyText(text, from) {
    if (navigator.clipboard && navigator.clipboard.writeText && window.isSecureContext !== false) {
      return navigator.clipboard.writeText(text).then(function () { return true; },
        function () { return legacyCopy(text, from); });
    }
    return Promise.resolve(legacyCopy(text, from));
  }
  function copied(btn) {
    toast(msg("copied", "Copied"));
    if (!btn) return;
    var label = btn.querySelector("span");
    var old = label ? label.textContent : null;
    btn.classList.add("copied");
    if (label) label.textContent = msg("copied", "Copied");
    setTimeout(function () {
      btn.classList.remove("copied");
      if (label && old !== null) label.textContent = old;
    }, 1600);
  }
  // The AI link: the server signs an expiring link to the refs (only the caller's own videos); the
  // link, not the content, goes to the clipboard.
  function copyAiLink(refs, btn) {
    var body = refs.map(function (r) { return "ref=" + encodeURIComponent(r); }).join("&");
    return fetch("/ai-link", {
      method: "POST", body: body, credentials: "same-origin",
      headers: { Accept: "application/json", "Content-Type": "application/x-www-form-urlencoded" }
    }).then(function (r) {
      return r.json().then(function (j) { return r.ok && j.url ? j.url : Promise.reject(j); });
    }).then(function (url) {
      return copyText(url, btn);
    }).then(function (ok) {
      if (ok) copied(btn);
      return ok;
    }, function (j) {
      toast((j && j.error) || msg("ai_link_failed", "The AI link could not be created. Please try again."), 3000);
      return false;
    });
  }
  doc.addEventListener("click", function (ev) {
    var al = ev.target.closest("[data-ai-link]");
    if (al) {
      ev.preventDefault();
      copyAiLink(al.getAttribute("data-ai-link").split(" "), al);
      return;
    }
    var b = ev.target.closest("[data-copy]");
    if (b) {
      ev.preventDefault();
      copyText(b.getAttribute("data-copy"), b).then(function (ok) { if (ok) copied(b); });
      return;
    }
    if (ev.target.closest("[data-copy-fallback-close]")) closeFallback(true);
  });
  doc.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape" && fallback && !fallback.hidden) closeFallback(true);
  });

  // ---- select mode, shared by the sources list and the entries list --------------------------
  // Long press or the Select toggle ticks rows. The sources list can copy the ticked refs (clipboard
  // only); both lists can delete them (cannot be undone) or re-index them (queue them for a full
  // re-run), each after a native confirmation.
  Pane.define(function (pane) {
  var selList = $("section.list[data-select-kind]", pane);
  if (selList) {
    var selToggle = $("[data-select-toggle]", selList), selBar = $("#select-bar", selList);
    var selCount = $("#select-count", selList), selCopy = $("[data-select-copy]", selList), selAi = $("[data-select-ai-link]", selList);
    var selDelete = $("[data-select-delete]", selList), selReindex = $("[data-select-reindex]", selList), confirmBox = $("[data-confirm-dialog]", selList);
    var selMerge = $("[data-select-merge]", selList);
    var entryOf = {}, mergeChoices = $("[data-merge-choices]", confirmBox);
    var selMax = parseInt(selList.getAttribute("data-select-max"), 10) || 20;
    var template = selList.getAttribute("data-claude-template") || "";
    var picked = [], refOf = {}, selecting = false, deleting = false, action = "delete";

    function boxes() { return $$("input[type=checkbox][data-pick]", selList); }
    function syncSelection() {
      var full = picked.length >= selMax;
      boxes().forEach(function (cb) {
        cb.checked = picked.indexOf(cb.getAttribute("data-pick")) >= 0;
        cb.disabled = full && !cb.checked;
      });
      if (selCount) {
        var text = picked.length ? selCount.getAttribute("data-fmt").replace("{n}", picked.length) : "";
        if (full) text += " · " + selCount.getAttribute("data-limit");
        // the number first, the words apart: at phone width only the number has room
        var num = picked.length ? String(picked.length) : "", at = text.indexOf(num), words = document.createElement("span");
        words.className = "select-count-words";
        words.textContent = text.slice(at + num.length);
        selCount.textContent = text.slice(0, at + num.length);
        selCount.appendChild(words);
      }
      if (selMerge) selMerge.disabled = deleting || !canMerge();
      if (selCopy) selCopy.disabled = !picked.length;
      if (selAi) selAi.disabled = !picked.length;
      if (selDelete) selDelete.disabled = !picked.length || deleting;
      if (selReindex) selReindex.disabled = !picked.length || deleting;
    }
    function canMerge() {
      return picked.length >= 2 && picked.every(function (id) {
        return entryOf[id] && entryOf[id].type === entryOf[picked[0]].type;
      });
    }
    function applySelectMode() {
      selList.classList.toggle("selecting", selecting);
      if (selToggle) {
        selToggle.setAttribute("aria-pressed", String(selecting));
        selToggle.textContent = selToggle.getAttribute(selecting ? "data-label-done" : "data-label-select");
      }
      if (selBar) selBar.hidden = !selecting;
      // while selecting, the checkbox is the row's tab stop (the row link would toggle it anyway)
      $$(".src-item > a.row", selList).forEach(function (a) {
        if (selecting) a.setAttribute("tabindex", "-1"); else a.removeAttribute("tabindex");
      });
      syncSelection();
    }
    function setSelecting(on, refocus) {
      selecting = on;
      if (!on) { picked = []; refOf = {}; entryOf = {}; }
      applySelectMode();
      if (!on && refocus && selToggle) selToggle.focus();
    }
    function toggleId(id, cb) {
      var i = picked.indexOf(id);
      if (i >= 0) picked.splice(i, 1);
      else if (picked.length < selMax) {
        picked.push(id);
        if (cb && cb.hasAttribute("data-entry-type")) {
          var row = cb.closest(".src-item"), image = $("img", row);
          entryOf[id] = { type: cb.getAttribute("data-entry-type"), label: cb.getAttribute("data-type-label"),
            name: $(".name", row).textContent, image: image ? image.getAttribute("src") : "" };
        }
        if (cb && cb.hasAttribute("data-ref")) refOf[id] = cb.getAttribute("data-ref");
      }
      syncSelection();
    }
    selList.addEventListener("rxlongpress", function (ev) {
      var item = ev.target.closest(".src-item"), cb = item && item.querySelector("input[data-pick]");
      if (!cb) return;
      setSelecting(true, false);
      if (picked.indexOf(cb.getAttribute("data-pick")) < 0) toggleId(cb.getAttribute("data-pick"), cb);
    });
    if (selToggle) selToggle.addEventListener("click", function () { setSelecting(!selecting, false); });
    selList.addEventListener("change", function (ev) {
      var cb = ev.target.closest("input[type=checkbox][data-pick]");
      if (cb) toggleId(cb.getAttribute("data-pick"), cb);
    });
    selList.addEventListener("click", function (ev) {
      if (!selecting) return;
      var a = ev.target.closest(".src-item > a.row");
      if (!a) return;
      ev.preventDefault();
      var cb = a.parentNode.querySelector("input[type=checkbox][data-pick]");
      if (cb) toggleId(cb.getAttribute("data-pick"), cb);
    });
    if (selCopy) selCopy.addEventListener("click", function () {
      if (!picked.length) return;
      var refs = picked.map(function (id) { return refOf[id]; }).filter(Boolean);
      var line = template.replace("{refs}", refs.join(" "));  // the text comes from the server
      copyText(line, selCopy).then(function (ok) { if (ok) { copied(selCopy); setSelecting(false, true); } });
    });

    if (selAi) selAi.addEventListener("click", function () {
      if (!picked.length) return;
      var refs = picked.map(function (id) { return refOf[id]; }).filter(Boolean);
      copyAiLink(refs, selAi).then(function (ok) { if (ok) setSelecting(false, true); });
    });

    // -- delete: ask first, post the ids, then let the rows go ---------------------------------
    function ct(key) { return confirmBox.getAttribute("data-t-" + key) || ""; }
    function fill(text, n) { return text.replace("{n}", n); }
    function showConfirmError(text) {
      var err = $("[data-confirm-err]", confirmBox);
      err.textContent = text || ""; err.hidden = !text;
    }
    function busyConfirm(on) {
      deleting = on;
      $$("[data-confirm-ok], [data-confirm-cancel], input[type=radio]", confirmBox).forEach(function (b) { b.disabled = on; });
      syncSelection();
    }
    function rowsLeave(ids) {
      var reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      boxes().forEach(function (cb) {
        if (ids.indexOf(cb.getAttribute("data-pick")) < 0) return;
        var item = cb.closest(".src-item");
        if (reduce) { item.remove(); return; }
        item.style.height = item.offsetHeight + "px";
        void item.offsetWidth;
        item.classList.add("leaving");
        setTimeout(function () { item.remove(); }, 320);
      });
      // pages that mirror the list (the Dates counts, its calendar) catch up; rows still fading count as gone
      selList.dispatchEvent(new CustomEvent("rxrowsleft", { bubbles: true, detail: { ids: ids } }));
    }
    function forgetSaved(ids) {  // the offline reading copies of what is gone (sw.js "forget")
      try {
        if (ids.length && navigator.serviceWorker && navigator.serviceWorker.controller)
          navigator.serviceWorker.controller.postMessage({ forget: ids });
      } catch (e) { /* the saved copy is a convenience */ }
    }
    function afterDelete(res) {
      var gone = res.removed || [], busy = (res.busy || []).length, parts = [];
      if (gone.length) parts.push(fill(ct(gone.length === 1 ? "done-one" : "done-other"), gone.length));
      if (busy) parts.push(fill(ct(busy === 1 ? "busy-one" : "busy-other"), busy));
      var text = parts.join(" · "), ids = gone.concat(res.entries || []);
      // the reading pane must not keep showing something that no longer exists
      var open = $("[aria-current]", selList), shown = ids.indexOf(location.pathname.split("/").pop()) >= 0;
      var openBox = open && open.parentNode.querySelector("input[data-pick]");
      if (openBox && gone.indexOf(openBox.getAttribute("data-pick")) >= 0) shown = true;
      forgetSaved(ids);
      if (shown) {
        try { sessionStorage.setItem("rx-toast", text); } catch (e) { /* ignore */ }
        location.replace(selList.getAttribute("data-after-url") || "/");
        return;
      }
      rowsLeave(gone);
      setSelecting(false, true);
      if (text) toast(text, 4200);
    }
    function askAction(which) {
      if (!picked.length || deleting || !confirmBox) return;
      if (which === "merge" && !canMerge()) return;
      action = which;
      var manual = which === "merge";
      var re = which === "reindex", pre = re ? "reindex-" : "";
      var n = picked.length, title = fill(ct(pre + (n === 1 ? "title-one" : "title-other")), n);
      var ok = $("[data-confirm-ok]", confirmBox);
      if (!confirmBox.hasAttribute("data-label-delete")) confirmBox.setAttribute("data-label-delete", ok.textContent);
      if (manual) title = ct("merge-title");
      ok.textContent = manual ? ct("merge-ok") : re ? ct("reindex-ok") : confirmBox.getAttribute("data-label-delete");
      ok.classList.toggle("danger", !re && !manual);  // Re-index is no danger: a plain filled button
      ok.classList.toggle("primary", re || manual);
      $("[data-confirm-title]", confirmBox).textContent = title;
      var explanation = ct(manual ? "merge-text" : re ? "reindex-text" : "text");
      $("[data-confirm-text]", confirmBox).textContent = explanation;
      if (mergeChoices) {
        mergeChoices.replaceChildren();
        mergeChoices.hidden = which !== "merge";
        if (which === "merge") picked.forEach(function (id, i) {
          var entry = entryOf[id], label = doc.createElement("label"), radio = doc.createElement("input");
          radio.type = "radio"; radio.name = "merge-keep"; radio.value = id; radio.checked = i === 0;
          label.appendChild(radio);
          if (entry.image) {
            var image = doc.createElement("img"); image.src = entry.image; image.alt = "";
            label.appendChild(image);
          }
          var text = doc.createElement("span");
          text.textContent = entry.name + " · " + entry.label;
          var hint = doc.createElement("small"); hint.textContent = ct("merge-keep");
          text.appendChild(hint); label.appendChild(text); mergeChoices.appendChild(label);
        });
      }
      showConfirmError("");
      if (typeof confirmBox.showModal === "function") confirmBox.showModal();
      else if (which === "merge") confirmBox.setAttribute("open", "");
      else if (window.confirm(title + "\n" + explanation)) runAction();
    }
    function afterReindex(res) {
      var parts = [];
      [["queued", "reindex-queued"], ["busy", res.busy === 1 ? "reindex-busy-one" : "reindex-busy-other"], ["over_limit", "reindex-over"],
       ["skipped", "reindex-skipped"], ["failed", "reindex-failed"]].forEach(function (k) {
        if (res[k[0]]) parts.push(fill(ct(k[1]), res[k[0]]));
      });
      setSelecting(false, true);  // the rows stay where they are
      toast(parts.join(" \u00b7 ") || ct("reindex-none"), 4200);
    }
    function runAction() {
      var re = action === "reindex", manual = action === "merge";
      var body = new URLSearchParams();
      picked.forEach(function (id) { body.append("id", id); });
      if (action === "merge") {
        var keep = $("input[name=merge-keep]:checked", mergeChoices);
        if (!keep) return;
        body.append("keep", keep.value);
      }
      busyConfirm(true);
      showConfirmError("");
      function failed(text) {
        busyConfirm(false);
        // nothing was removed: the selection stays so the owner can try again
        text = text || (manual ? ct("merge-offline") : re ? ct("reindex-offline") : msg("delete_failed", "Nothing was deleted. Please try again."));
        if (confirmBox.open) showConfirmError(text); else toast(text, 4200);
      }
      postJSON(selList.getAttribute(manual ? "data-merge-url" : re ? "data-reindex-url" : "data-delete-url"), body).then(function (res) {
        if (!res.ok) { failed(res.json.error); return; }
        busyConfirm(false);
        if (confirmBox.open) confirmBox.close();
        if (action === "merge") {
          forgetSaved(picked);
          try { sessionStorage.setItem("rx-toast", ct("merge-done")); } catch (e) { /* ignore */ }
          // Refresh the kept row and the reading pane, whose contents changed too.
          var removed = res.json.removed || [];
          var open = $("[aria-current]", selList), openBox = open && open.parentNode.querySelector("input[data-pick]");
          if (removed.indexOf(location.pathname.split("/").pop()) >= 0 ||
              (openBox && removed.indexOf(openBox.getAttribute("data-pick")) >= 0))
            location.replace(selList.getAttribute("data-after-url"));
          else location.reload();
        } else if (re) afterReindex(res.json); else afterDelete(res.json);
      }, function () { failed(""); });
    }
    if (selDelete && confirmBox) {
      selDelete.addEventListener("click", function () { askAction("delete"); });
      if (selMerge) selMerge.addEventListener("click", function () { askAction("merge"); });
      if (selReindex) selReindex.addEventListener("click", function () { askAction("reindex"); });
      $("[data-confirm-ok]", confirmBox).addEventListener("click", runAction);
      $("[data-confirm-cancel]", confirmBox).addEventListener("click", function () { confirmBox.close(); });
      confirmBox.addEventListener("cancel", function (ev) { if (deleting) ev.preventDefault(); });
      confirmBox.addEventListener("close", function () {
        var back = action === "merge" ? selMerge : action === "reindex" ? selReindex : selDelete;
        if (selecting && back && !back.disabled) back.focus();
      });
      confirmBox.addEventListener("click", function (ev) {
        if (ev.target === confirmBox && !deleting) confirmBox.close();
      });
    }

    // the page left the view that has the checkboxes (Dates: Month, Week): leave select mode too
    selList.addEventListener("rxselectoff", function () { if (selecting) setSelecting(false, false); });
    doc.addEventListener("listswap", function () { if (Pane.isActive(pane)) applySelectMode(); });
    doc.addEventListener("keydown", function (ev) {
      if (ev.key !== "Escape" || !selecting || !Pane.isActive(pane)) return;
      if (confirmBox && confirmBox.open) return;
      if (pop && pop.classList.contains("open")) return;
      if (sheet && sheet.classList.contains("open")) return;
      if (fallback && !fallback.hidden) return;
      setSelecting(false, true);
    });
  }
  });
  try {  // a delete that ended on another page (the open item was removed) leaves its message here
    var later = sessionStorage.getItem("rx-toast");
    if (later) { sessionStorage.removeItem("rx-toast"); toast(later, 4200); }
  } catch (e) { /* ignore */ }

  // One viewer for frames, the hero and the owner's photo gallery. Native dialog traps focus.
  var viewer = $("[data-image-viewer]"), gallery = [], imageIndex = 0, viewerFrom = null;
  var viewerScroll = 0, viewerTheme = [];
  function renderPicture() {
    var link = gallery[imageIndex], img = $("[data-viewer-image]", viewer);
    img.src = link.href; img.alt = $("img", link).alt;
    $("[data-viewer-count]", viewer).textContent = (imageIndex + 1) + " / " + gallery.length;
    $("[data-viewer-prev]", viewer).hidden = gallery.length < 2;
    $("[data-viewer-next]", viewer).hidden = gallery.length < 2;
    var actions = $("[data-viewer-actions]", viewer);
    actions.replaceChildren();
    if (doc.body.classList.contains("is-saved")) return;
    var photo = link.closest(".photo");
    if (!photo) return;
    var badge = $(".photo-main", photo);
    if (badge) actions.appendChild(badge.cloneNode(true));
    $$("form", photo).forEach(function (form) {
      var original = $("button", form), button = original.cloneNode(true);
      button.type = "button";
      button.className = "viewer-action" + (form.hasAttribute("data-photo-delete") ? " viewer-delete" : "");
      if (form.hasAttribute("data-photo-delete")) button.textContent = original.getAttribute("aria-label");
      button.addEventListener("click", function () { form.requestSubmit(); });
      actions.appendChild(button);
    });
  }
  function showViewer() {
    if (viewer.open) return;
    viewerTheme = $$('meta[name="theme-color"]').map(function (meta) {
      var value = meta.content; meta.content = "#111111"; return { meta: meta, value: value };
    });
    viewerScroll = window.scrollY;
    doc.body.style.top = -viewerScroll + "px";
    doc.body.classList.add("viewer-open");
    viewer.showModal();
    $("[data-viewer-close]", viewer).focus();
  }
  function openPicture(link) {
    viewerFrom = link;
    // An own photo used as the hero still offers its editing actions.
    var own = $$('.photo [data-gallery]').find(function (a) { return a.href === link.href; });
    if (own) link = own;
    gallery = $$('[data-gallery="' + link.getAttribute("data-gallery") + '"]');
    imageIndex = gallery.indexOf(link);
    renderPicture();
    history.pushState(Object.assign({}, history.state, { reeldexViewer: true }), "");
    showViewer();
  }
  function hideViewer() {
    viewer.close();
    viewerTheme.forEach(function (item) { item.meta.content = item.value; });
    doc.body.classList.remove("viewer-open"); doc.body.style.top = "";
    window.scrollTo(0, viewerScroll);
    if (viewerFrom && viewerFrom.isConnected) viewerFrom.focus({ preventScroll: true });
  }
  function closePicture() { if (viewer.open) history.back(); }
  function stepPicture(delta) {
    imageIndex = (imageIndex + delta + gallery.length) % gallery.length;
    renderPicture();
  }
  if (viewer) {
    doc.addEventListener("click", function (ev) {
      var link = ev.target.closest("[data-gallery]");
      if (!link || ev.ctrlKey || ev.metaKey || ev.shiftKey || ev.altKey || ev.button) return;
      ev.preventDefault(); openPicture(link);
    });
    viewer.addEventListener("click", function (ev) {
      if (ev.target === viewer || ev.target.classList.contains("viewer-stage") || ev.target.closest("[data-viewer-close]")) closePicture();
      else if (ev.target.closest("[data-viewer-prev]")) stepPicture(-1);
      else if (ev.target.closest("[data-viewer-next]")) stepPicture(1);
    });
    viewer.addEventListener("cancel", function (ev) { ev.preventDefault(); closePicture(); });
    viewer.addEventListener("keydown", function (ev) {
      if (ev.key === "ArrowLeft" || ev.key === "ArrowRight") {
        ev.preventDefault(); stepPicture(ev.key === "ArrowLeft" ? -1 : 1);
      }
    });
    window.addEventListener("popstate", function () {
      if (history.state && history.state.reeldexViewer && gallery.length) { renderPicture(); showViewer(); }
      else if (viewer.open) hideViewer();
    });
    var swipe = null;
    viewer.addEventListener("touchstart", function (ev) {
      swipe = ev.touches.length === 1 ? { x: ev.touches[0].clientX, y: ev.touches[0].clientY } : null;
    }, { passive: true });
    viewer.addEventListener("touchend", function (ev) {
      if (!swipe) return;
      var dx = ev.changedTouches[0].clientX - swipe.x, dy = ev.changedTouches[0].clientY - swipe.y;
      swipe = null;
      if (Math.abs(dx) > 50 && Math.abs(dx) > Math.abs(dy) * 1.5) stepPicture(dx < 0 ? 1 : -1);
    }, { passive: true });
    viewer.addEventListener("touchcancel", function () { swipe = null; }, { passive: true });
  }

  // Android needs contextmenu cancellation; touch-callout alone only covers iOS.
  function touchUI() { return window.matchMedia("(pointer: coarse)").matches; }
  doc.addEventListener("contextmenu", function (ev) {
    if (touchUI() && !isTyping(ev.target) && ev.target.closest(".shell a, .shell img, .shell button, .shell summary, .image-viewer")) ev.preventDefault();
  });
  doc.addEventListener("dragstart", function (ev) {
    if (ev.target.closest(".shell a, .shell img, .image-viewer img")) ev.preventDefault();
  });
  var pressTimer = null, press = null, swallowed = null;
  function cancelPress() { clearTimeout(pressTimer); pressTimer = null; press = null; }
  doc.addEventListener("touchstart", function (ev) {
    cancelPress(); swallowed = null;
    if (!touchUI() || ev.touches.length !== 1 || isTyping(ev.target)) return;
    var target = ev.target.closest(".src-item > a.row, .photo [data-gallery]");
    if (!target || (target.closest(".photo") && doc.body.classList.contains("is-saved"))) return;
    press = { x: ev.touches[0].clientX, y: ev.touches[0].clientY, target: target };
    pressTimer = setTimeout(function () {
      var target = press.target;
      swallowed = { target: target, until: Date.now() + 1200 };
      if (target.closest(".photo")) openPicture(target);
      else target.dispatchEvent(new CustomEvent("rxlongpress", { bubbles: true }));
      if (navigator.vibrate && (!navigator.userActivation || navigator.userActivation.hasBeenActive)) navigator.vibrate(10);
      cancelPress();
    }, 450);
  }, { passive: true });
  doc.addEventListener("touchmove", function (ev) {
    if (press && (ev.touches.length !== 1 || Math.hypot(ev.touches[0].clientX - press.x, ev.touches[0].clientY - press.y) > 10)) cancelPress();
  }, { passive: true });
  doc.addEventListener("scroll", cancelPress, true);
  doc.addEventListener("touchend", cancelPress, { passive: true });
  doc.addEventListener("touchcancel", cancelPress, { passive: true });
  doc.addEventListener("click", function (ev) {
    if (swallowed && Date.now() < swallowed.until && swallowed.target.contains(ev.target)) {
      ev.preventDefault(); ev.stopImmediatePropagation(); swallowed = null;
    }
  }, true);

  // ---- calendar warm-up: once the page is idle, fetch the events of the months /dates shows first
  // (last, this and next month: the month grid reaches into its neighbours). The worker keeps the
  // answers, so opening Termine paints at once and refreshes behind. Not on /dates itself (it loads
  // them anyway), not offline, not with Data Saver, not with a worker that is not yet in control,
  // and at most every WARM_EVERY_MS. Never before the page is loaded and idle: no first-paint cost.
  var WARM_EVERY_MS = 10 * 60 * 1000;
  function warmCalendar() {
    try {
      if (location.pathname === "/dates" || navigator.onLine === false) return;
      if (navigator.connection && navigator.connection.saveData) return;
      if (!navigator.serviceWorker || !navigator.serviceWorker.controller) return;
      var last = 0;
      try { last = +localStorage.getItem("reeldex.warm.events") || 0; } catch (e) { /* private mode */ }
      if (Date.now() - last < WARM_EVERY_MS) return;
      try { localStorage.setItem("reeldex.warm.events", String(Date.now())); } catch (e) { /* ignore */ }
      var now = new Date(), urls = [];
      function p2(n) { return (n < 10 ? "0" : "") + n; }
      for (var d = -1; d <= 1; d++) {
        var a = new Date(now.getFullYear(), now.getMonth() + d, 1), z = new Date(a.getFullYear(), a.getMonth() + 1, 1);
        var day = function (x) { return x.getFullYear() + "-" + p2(x.getMonth() + 1) + "-" + p2(x.getDate()); };
        urls.push("/dates/events?start=" + day(a) + "&end=" + day(z)); // the same address dates.js asks for
      }
      urls.reduce(function (chain, u) {
        return chain.then(function () { return fetch(u, { credentials: "same-origin", headers: { Accept: "application/json" } }); });
      }, Promise.resolve()).catch(function () {});
    } catch (e) { /* a warm-up must never matter */ }
  }
  // ---- background work after the page is shown ------------------------------------------------
  // Everything below waits until the page has loaded and the browser is idle, so that none of it
  // competes with the page being looked at (first visit: the worker's install fetches the precache
  // and the map library, about 0.8 MB). In a page that is only being prerendered it waits for
  // activation as well.
  function whenIdle(delay, fn) {
    var go = function () {
      var run = function () {
        setTimeout(function () {
          if (typeof requestIdleCallback === "function") requestIdleCallback(fn, { timeout: 4000 }); else fn();
        }, delay);
      };
      // the Map page is not done at "load": its tiles are still coming in
      var big = document.querySelector('#map[data-map="large"]');
      if (!big || big.hasAttribute("data-map-idle")) { run(); return; }
      var fired = false, once = function () { if (!fired) { fired = true; run(); } };
      document.addEventListener("reeldex:mapidle", once, { once: true });
      setTimeout(once, 8000);
    };
    var start = function () { if (document.readyState === "complete") go(); else window.addEventListener("load", go); };
    if (window.reeldexWhenShown) window.reeldexWhenShown(start); else start();
  }

  whenIdle(2500, warmCalendar);

  // a merge by a plain form (/duplicates) names the entries: drop their saved offline copies
  var gone = document.querySelector("[data-forget]");
  if (gone && navigator.serviceWorker && navigator.serviceWorker.controller)
    navigator.serviceWorker.controller.postMessage({ forget: gone.getAttribute("data-forget").split(" ") });

  // ---- installable app: register the worker (the site works the same if this fails) -----
  if ("serviceWorker" in navigator) {
    var register = function () { navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(function () {}); };
    // The Map page registers at once, as before: measured, its first (cold) open is about 0.3 s
    // faster that way. Every other page lets itself finish first.
    if (document.querySelector('#map[data-map="large"]')) {
      var onLoad = function () { if (document.readyState === "complete") register(); else window.addEventListener("load", register); };
      if (window.reeldexWhenShown) window.reeldexWhenShown(onLoad); else onLoad();
    } else whenIdle(600, register);
  }

  // ---- instant tabs: prerender the other main tabs ---------------------------------------------
  // Speculation Rules (Chrome/Edge, installed app included; elsewhere nothing happens): the
  // browser loads the other tabs hidden, so tapping one is an activation, not a page load. Added
  // only after the page is loaded and idle, a moment after the worker's install, so it never
  // competes with the visible page. The server answers these pages like any other GET (they read
  // and change nothing); scripts that must not run hidden use reeldexWhenShown. Not with Data
  // Saver, offline or on a saved offline copy. A page that sat prerendered for a while asks for a
  // fresh list when it is shown (listrefresh); the map checks its places the same way.
  var PRERENDER_STALE_MS = 15000, MAP_AFTER_MS = 3000;
  function speculate() {
    try {
      if (document.prerendering || navigator.onLine === false) return;
      if (window.reeldexShell) return; // the app shell switches tabs without a navigation: nothing to prerender
      if (navigator.connection && navigator.connection.saveData) return;
      if (document.body.classList.contains("is-saved")) return;
      if (!HTMLScriptElement.supports || !HTMLScriptElement.supports("speculationrules")) return;
      var urls = [];
      Array.prototype.forEach.call(document.querySelectorAll("nav.tabbar a.tab:not([aria-current])"), function (a) {
        var u = new URL(a.getAttribute("href"), location.href);
        if (u.origin === location.origin && urls.indexOf(u.pathname) < 0) urls.push(u.pathname);
      });
      // order: this page first (it is loaded and idle by now), then the light tabs, the map last
      // (the heaviest: WebGL, style, tiles), a few seconds after the others had their turn
      var add = function (list) {
        if (!list.length) return;
        var rules = document.createElement("script");
        rules.type = "speculationrules";
        rules.textContent = JSON.stringify({ prerender: [{ source: "list", urls: list, eagerness: "immediate" }] });
        document.head.appendChild(rules);
      };
      add(urls.filter(function (p) { return p !== "/map"; }));
      if (urls.indexOf("/map") >= 0) setTimeout(function () { add(["/map"]); }, MAP_AFTER_MS);
    } catch (e) { /* an enhancement only */ }
  }
  whenIdle(1800, speculate);
  if (document.prerendering) {
    document.addEventListener("prerenderingchange", function () {
      // shown now: what the server has may be newer than what this page loaded
      if (performance.now() > PRERENDER_STALE_MS) document.dispatchEvent(new Event("listrefresh"));
    }, { once: true });
  }
})();
