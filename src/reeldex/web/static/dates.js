/* The /dates page. One page, three views: the server-rendered list, and the month and the week as
 * views of the vendored FullCalendar (vendor/fullcalendar). The library owns the grid, the date
 * maths, the navigation and the multi-day bars; this file only glues it to the app:
 *   - events come from /dates/events (one request per calendar month the view touches, so the
 *     service worker's saved copies are reusable offline),
 *   - choosing a day, a view or a period never leaves the page; the address bar follows
 *     (replaceState for the day, pushState for the view and the period),
 *   - the entries of the chosen day are listed under the calendar.
 * The address: /dates?view=list|month|week&d=YYYY-MM-DD. Old links (?m=YYYY-MM, ?w=YYYY-MM-DD) work. */
window.reeldexPane.define(function (pane) {
  "use strict";
  var root = pane.querySelector("[data-dates]");
  if (!root) return;
  var T = root.dataset;
  var VIEWS = { month: "dayGridMonth", week: "dayGridWeek" };
  var NAMES = { dayGridMonth: "month", dayGridWeek: "week" };
  var STORE = "reeldex.dates.view", TYPES_STORE = "reeldex.dates.types";
  var els = {
    switchBtns: root.querySelectorAll("[data-set-view]"), thumb: root.querySelector(".cal-thumb"),
    list: root.querySelector('[data-panel="list"]'), cal: root.querySelector('[data-panel="cal"]'),
    ec: root.querySelector("[data-ec]"), types: root.querySelector("[data-types]"), grid: root.querySelector(".dates-grid"),
    title: root.querySelector("[data-day-title]"), day: root.querySelector("[data-day-list]"),
    dayBox: root.querySelector(".dates-day")
  };
  var reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)");
  var cal = null, state = { view: "list", day: "" }, building = false;
  var months = {}; // "YYYY-MM" -> promise of that month's events
  var loaded = {}; // "YYYY-MM" -> events, once in
  var order = ["list", "month", "week"];

  function motion() { return !(reduced && reduced.matches); }
  function pad(n) { return (n < 10 ? "0" : "") + n; }
  function iso(d) { return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()); }
  function parse(s) { var m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(s || ""); return m ? new Date(+m[1], +m[2] - 1, +m[3]) : null; }
  function validDay(s) { var d = parse(s); return d && iso(d) === s && d.getFullYear() >= 2000 && d.getFullYear() <= 2100 ? s : ""; }
  function today() { return iso(new Date()); }
  function monthKey(d) { return d.getFullYear() + "-" + pad(d.getMonth() + 1); }
  function addDays(s, n) { var d = parse(s); d.setDate(d.getDate() + n); return iso(d); }
  function store(op, v) {
    try { if (op === "get") return localStorage.getItem(STORE); localStorage.setItem(STORE, v); } catch (e) { /* private mode */ }
    return null;
  }

  // ---- address -----------------------------------------------------------------------------
  function readUrl() {
    var q = new URLSearchParams(location.search), view = q.get("view");
    var day = validDay(q.get("d")) || validDay(q.get("w"));
    var m = /^(\d{4})-(\d{1,2})$/.exec(q.get("m") || "");
    if (!day && m) { // the old month link: the 1st, or today when it lies in that month
      var first = m[1] + "-" + pad(+m[2]) + "-01";
      day = validDay(first);
      if (day && today().slice(0, 7) === first.slice(0, 7)) day = today();
    }
    if (!VIEWS[view] && view !== "list") view = day ? "month" : (store("get") || T.startView || "list");
    if (!VIEWS[view] && view !== "list") view = "list";
    return { view: view, day: day || validDay(T.startDay) || today() };
  }
  function urlFor(s) { return "/dates?view=" + s.view + (s.view === "list" ? "" : "&d=" + s.day); }
  function stamp() { return Object.assign({}, history.state, { rxCal: 1 }); }
  function writeUrl(push) {
    try {
      if (push) history.pushState(stamp(), "", urlFor(state));
      else history.replaceState(stamp(), "", urlFor(state));
    } catch (e) { /* ignore */ }
  }

  // ---- events --------------------------------------------------------------------------------
  function loadMonth(key) {
    if (months[key]) return months[key];
    var y = +key.slice(0, 4), m = +key.slice(5), next = new Date(y, m, 1);
    var url = "/dates/events?start=" + key + "-01&end=" + iso(next);
    months[key] = fetch(url, { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then(function (r) { if (!r.ok) throw new Error("status " + r.status); return r.json(); })
      .then(function (j) { loaded[key] = j.events || []; chips(); return loaded[key]; })
      .catch(function (e) { delete months[key]; throw e; });
    return months[key];
  }
  function keysBetween(start, end) { // calendar months touched by [start, end)
    var out = [], d = new Date(start.getFullYear(), start.getMonth(), 1);
    while (d < end) { out.push(monthKey(d)); d.setMonth(d.getMonth() + 1); }
    return out;
  }
  // ---- event types: chips above the calendar, filtering on the client ------------------------
  // One chip per type the model coined (key = the label; "" = entries without one yet, shown as
  // "Other"), with its number of entries among the months loaded so far. Labels are untrusted
  // text: only ever set with textContent. The chosen set is remembered per viewer; a remembered
  // type that does not exist (any more) is ignored. No selection means all.
  var picked = (function () {
    try {
      var v = JSON.parse(localStorage.getItem(TYPES_STORE) || "[]");
      return Array.isArray(v) ? v.filter(function (s) { return typeof s === "string"; }) : [];
    } catch (e) { return []; }
  })();
  var chipList = [], chipSig = "";
  function typeOf(e) { return (e.extendedProps && e.extendedProps.eventType) || ""; }
  function effective() { // the picked types that exist among the chips
    var have = {}; chipList.forEach(function (c) { have[c.key] = 1; });
    return picked.filter(function (k) { return have[k]; });
  }
  function wanted(e) { var sel = effective(); return !sel.length || sel.indexOf(typeOf(e)) >= 0; }
  function countTypes() {
    var by = {}, seen = {};
    Object.keys(loaded).forEach(function (k) {
      loaded[k].forEach(function (e) {
        var id = e.extendedProps.entry;
        if (seen[id]) return;
        seen[id] = 1;
        by[typeOf(e)] = (by[typeOf(e)] || 0) + 1;
      });
    });
    return Object.keys(by).map(function (t) { return { key: t, n: by[t] }; }).sort(function (a, b) {
      if (!a.key !== !b.key) return a.key ? -1 : 1; // "Other" last
      return b.n - a.n || (a.key.toLowerCase() < b.key.toLowerCase() ? -1 : 1);
    });
  }
  function chip(label, n, on, key) {
    var b = el("button", "cal-chip");
    b.type = "button";
    b.setAttribute("aria-pressed", on ? "true" : "false");
    b.setAttribute("data-type", key == null ? "*" : "t:" + key);
    b.appendChild(el("span", "cal-chip-t", label));
    if (n != null) b.appendChild(el("span", "cal-chip-n", String(n)));
    return b;
  }
  function chips() {
    if (!els.types) return;
    chipList = countTypes();
    var sel = effective();
    var sig = chipList.map(function (c) { return c.key + "\u0001" + c.n; }).join("\u0002") + "|" + sel.join("\u0002");
    if (sig === chipSig) return;
    chipSig = sig;
    var many = chipList.length >= 2;
    els.types.hidden = !many;
    var f = document.activeElement;
    var active = f && f.getAttribute && els.types.contains(f) ? f.getAttribute("data-type") : null;
    els.types.textContent = "";
    if (!many) return;
    els.types.appendChild(chip(T.tAll, null, !sel.length, null));
    chipList.forEach(function (c) { els.types.appendChild(chip(c.key || T.tOther, c.n, sel.indexOf(c.key) >= 0, c.key)); });
    if (active != null) {
      var again = Array.prototype.filter.call(els.types.children, function (b) { return b.getAttribute("data-type") === active; })[0];
      if (again) again.focus();
    }
  }
  function toggleType(key) {
    if (key == null) picked = [];
    else {
      var cur = effective(), i = cur.indexOf(key);
      picked = i >= 0 ? cur.filter(function (k) { return k !== key; }) : cur.concat([key]);
      if (picked.length === chipList.length) picked = []; // all of them is the same as all
    }
    try { localStorage.setItem(TYPES_STORE, JSON.stringify(picked)); } catch (e) { /* private mode */ }
    chipSig = ""; chips();
    if (cal) cal.refetchEvents(); // from the loaded months: no request
    if (state.view !== "list") renderDay();
  }
  if (els.types) els.types.addEventListener("click", function (ev) {
    var b = ev.target.closest && ev.target.closest("[data-type]");
    if (!b || !els.types.contains(b)) return;
    var k = b.getAttribute("data-type");
    toggleType(k === "*" ? null : k.slice(2));
  });

  function fetchEvents(info, ok, fail) {
    Promise.all(keysBetween(info.start, info.end).map(loadMonth)).then(function (parts) {
      var seen = {}, out = [];
      var week = (info.end - info.start) / 864e5 <= 7; // the week keeps what starts or ends in it; what merely
      var a = iso(info.start), z = addDays(iso(info.end), -1); // runs through all of it is in the day list
      parts.forEach(function (p) {
        p.forEach(function (e) {
          if (seen[e.id]) return;
          seen[e.id] = 1;
          var x = e.extendedProps;
          if (!(week && x.from < a && x.to > z) && wanted(e)) out.push(e);
        });
      });
      ok(out);
    }, fail);
  }
  function eventsOn(day) { // one item per entry: the most telling kind of its ranges that day
    var keys = Object.keys(loaded), by = {}, rank = { start: 0, end: 1, run: 2 };
    keys.forEach(function (k) {
      loaded[k].forEach(function (e) {
        var p = e.extendedProps;
        if (p.from > day || p.to < day || !wanted(e)) return;
        var kind = p.from === day ? "start" : p.to === day ? "end" : "run";
        var cur = by[p.entry];
        if (!cur || rank[kind] < rank[cur.kind]) by[p.entry] = { kind: kind, ev: e };
      });
    });
    return Object.keys(by).map(function (k) { return by[k]; }).sort(function (a, b) {
      return rank[a.kind] - rank[b.kind] || a.ev.title.toLowerCase().localeCompare(b.ev.title.toLowerCase()) ||
        (a.ev.id < b.ev.id ? -1 : 1);
    });
  }

  // ---- the day under the calendar -----------------------------------------------------------
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }
  function itemNode(it) {
    var p = it.ev.extendedProps, box = el("div", "cal-item k-" + it.kind);
    box.setAttribute("data-entry", p.entry);
    var a = el("a", "cal-item-link"); a.href = "/entries/" + p.entry;
    if (p.photo) { var img = el("img", "lead"); img.src = p.photo; img.alt = ""; img.loading = "lazy"; a.appendChild(img); }
    else { a.appendChild(el("span", "lead tile t-" + p.type, p.initial)); }
    var txt = el("span", "txt");
    txt.appendChild(el("span", "name", it.ev.title));
    var meta = el("span", "meta");
    meta.appendChild(el("span", "date-range", p.span));
    var rest = [p.time, p.label, p.assumed ? T.tAssumed : ""].filter(Boolean);
    if (rest.length) meta.appendChild(document.createTextNode(" · " + rest.join(" · ")));
    txt.appendChild(meta);
    a.appendChild(txt);
    box.appendChild(a);
    if (p.webUrl) {
      var src = el("p", "cal-src faint", T.tWeb + ": ");
      var l = el("a", null, p.webHost); l.href = p.webUrl; l.target = "_blank"; l.rel = "noopener noreferrer nofollow";
      src.appendChild(l); box.appendChild(src);
    }
    return box;
  }
  function dayNode(items) {
    var frag = document.createDocumentFragment();
    if (!items.length) { frag.appendChild(el("p", "cal-none", T.tNone)); return frag; }
    [["start", T.tStarting], ["end", T.tEnding], ["run", T.tRunning]].forEach(function (g) {
      var sel = items.filter(function (i) { return i.kind === g[0]; });
      if (!sel.length) return;
      var wrap = el("div", "cal-items");
      sel.forEach(function (i) { wrap.appendChild(itemNode(i)); });
      if (g[0] === "run" && sel.length > 5) {
        var d = el("details", "cal-runs"), s = el("summary", null, g[1] + " · " + sel.length);
        d.appendChild(s); d.appendChild(wrap); frag.appendChild(d);
      } else {
        frag.appendChild(el("h3", "cal-group", g[1] + " · " + sel.length));
        frag.appendChild(wrap);
      }
    });
    return frag;
  }
  function dayTitle(day) {
    var d = parse(day), loc = T.lang === "en" ? "en-GB" : T.lang;
    var t = d.toLocaleDateString(loc, { weekday: "long", day: "numeric", month: "long", year: "numeric" });
    var h = document.createDocumentFragment();
    h.appendChild(document.createTextNode(t));
    if (day === today()) { h.appendChild(document.createTextNode(" ")); h.appendChild(el("span", "date-badge", T.tToday)); }
    return h;
  }
  var shown = null, paint = 0;
  function renderDay(flash) {
    var day = state.day, ticket = ++paint;
    var keys = []; // make sure the months the day lies in are in
    var d = parse(day); keys.push(monthKey(d));
    Promise.all(keys.map(loadMonth)).then(function () { return true; }, function () { return false; }).then(function (ok) {
      if (ticket !== paint) return;
      var items = ok ? eventsOn(day) : null;
      var box = els.day, before = box.offsetHeight;
      var fill = function () {
        els.title.textContent = "";
        els.title.appendChild(dayTitle(day));
        box.textContent = "";
        if (items) box.appendChild(dayNode(items)); else box.appendChild(el("p", "cal-none", T.tFailed));
        shown = day;
      };
      if (!motion() || shown === null || shown === day || !els.cal.offsetParent) { fill(); mark(flash); return; }
      // fade the old out, swap, glide the height to the new content, fade it in
      box.classList.add("is-out");
      setTimeout(function () {
        if (ticket !== paint) return;
        box.style.height = before + "px";
        fill();
        var after = box.scrollHeight;
        box.classList.remove("is-out"); box.classList.add("is-in");
        box.style.height = after + "px";
        setTimeout(function () { box.style.height = ""; box.classList.remove("is-in"); }, 260);
        mark(flash);
      }, 110);
    });
  }
  function reveal() { // phone: bring the chosen day's list up so it is not below the fold
    if (!window.matchMedia("(max-width: 767px)").matches) return;
    var r = els.dayBox.getBoundingClientRect(), h = window.innerHeight;
    if (r.top > h * 0.7) window.scrollBy({ top: r.top - h * 0.45, behavior: motion() ? "smooth" : "auto" });
  }
  function mark(entry) {
    if (!entry) return;
    var n = els.day.querySelector('[data-entry="' + entry + '"]');
    if (!n) return;
    n.classList.add("is-flash");
    if (n.scrollIntoView) n.scrollIntoView({ block: "nearest", behavior: motion() ? "smooth" : "auto" });
    setTimeout(function () { n.classList.remove("is-flash"); }, 1400);
  }

  // ---- state ---------------------------------------------------------------------------------
  var silent = false, silentTimer = 0, lastKey = "";
  function quietly(fn) { // changes made by this file, not by the person: datesSet must not push history
    silent = true; clearTimeout(silentTimer);
    try { fn(); } finally { silentTimer = setTimeout(function () { silent = false; }, 150); }
  }
  function inPeriod(day, view) { return day >= iso(view.currentStart) && day < iso(view.currentEnd); }
  function setPanel() {
    var showCal = state.view !== "list";
    els.list.hidden = showCal; els.cal.hidden = !showCal;
    els.switchBtns.forEach(function (b) {
      b.setAttribute("aria-pressed", b.getAttribute("data-set-view") === state.view ? "true" : "false");
    });
    root.setAttribute("data-mode", state.view);
    var panel = showCal ? els.cal : els.list;
    if (motion() && root.getAttribute("data-ready")) { panel.classList.remove("rise"); void panel.offsetWidth; panel.classList.add("rise"); }
  }
  function highlight() { if (cal) cal.select(state.day); } // the library's own selection marks the chosen day
  function select(day, flash) {
    state.day = day;
    highlight();
    writeUrl(false);
    renderDay(flash);
    reveal();
  }
  function headerText(i) { // weekday names; in the week the day number too (its cells have none)
    var wd = el("span", "rx-wd", i.date.toLocaleDateString(T.lang === "en" ? "en-GB" : T.lang, { weekday: "short" }));
    if (i.view.type !== "dayGridWeek") return { domNodes: [wd] };
    var box = el("span", "rx-hd");
    box.appendChild(wd);
    box.appendChild(el("span", "rx-dn" + (i.isToday ? " is-today" : ""), String(i.date.getDate())));
    return { domNodes: [box] };
  }
  function build() {
    quietly(function () {
      cal = new FullCalendar.Calendar(els.ec, {
        initialView: VIEWS[state.view], initialDate: state.day, firstDay: 1, locale: T.lang, height: "auto",
        aspectRatio: window.matchMedia("(max-width: 767px)").matches ? 0.95 : 1.35, borderless: true,
        dayHeaderContent: headerText, moreLinkClass: "rx-more", headerToolbarClass: "rx-tb", highlightClass: "rx-sel",
        eventOrder: "duration,start,title",
        headerToolbar: { start: "title", end: "today prev,next" },
        todayText: T.tToday, moreLinkText: function (n) { return "+" + n; },
        prevHint: function (t, unit) { return unit === "week" ? T.tPrevWeek : T.tPrevMonth; },
        nextHint: function (t, unit) { return unit === "week" ? T.tNextWeek : T.tNextMonth; },
        todayHint: T.tToday,
        dayMaxEvents: true, unselectAuto: false, selectable: false,
        events: fetchEvents,
        eventClass: function (i) { return "t-" + i.event.extendedProps.type; },
        datesSet: onDates, dateClick: onDay, eventClick: onEvent, moreLinkClick: onMore
      });
      cal.render();
      highlight();
    });
  }
  function onDates(info) {
    var name = NAMES[info.view.type] || state.view, start = iso(info.view.currentStart), key = name + start;
    if (key === lastKey) return;
    var dir = lastKey && lastKey.indexOf(name) === 0 && lastKey.slice(name.length) > start ? -1 : 1;
    lastKey = key;
    state.view = name;
    if (!inPeriod(state.day, info.view)) { // the chosen day left the shown period: today, else its first day
      state.day = inPeriod(today(), info.view) ? today() : start;
      highlight();
    }
    if (silent) return;
    setPanel(); store("set", state.view);
    writeUrl(true);
    renderDay();
    if (motion()) slide(dir);
  }
  function slide(dir) {
    var g = els.grid;
    g.classList.remove("to-next", "to-prev"); void g.offsetWidth;
    g.classList.add(dir > 0 ? "to-next" : "to-prev");
  }
  function onDay(info) {
    var day = info.dateStr.slice(0, 10);
    state.day = day;
    if (!inPeriod(day, cal.view)) { cal.gotoDate(day); return; } // a day of the neighbouring month
    select(day);
  }
  function onMore(info) { // "+3" opens the day below, where the whole day is listed anyway
    var cell = info.jsEvent.target.closest && info.jsEvent.target.closest("[data-date]");
    if (cell) onDay({ dateStr: cell.getAttribute("data-date") });
    return true; // no popover: the library opens one when this returns nothing or a view name
  }
  function dayAt(x, y) { // the day cell under a point (a tap on a bar)
    var stack = document.elementsFromPoint(x, y);
    for (var i = 0; i < stack.length; i++) {
      var d = stack[i].getAttribute && stack[i].getAttribute("data-date");
      if (d) return d.slice(0, 10);
    }
    return "";
  }
  function onEvent(info) {
    var p = info.event.extendedProps, day = dayAt(info.jsEvent.clientX, info.jsEvent.clientY) || state.day;
    if (day < p.from || day > p.to) day = p.from;
    state.day = day;
    if (!inPeriod(day, cal.view)) { cal.gotoDate(day); return; }
    select(day, p.entry);
  }
  function apply(s, push) { // go to a view and day: a press on the switch, or back/forward
    state.day = s.day; state.view = s.view;
    setPanel();
    if (s.view !== "list") {
      root.dispatchEvent(new Event("rxselectoff")); // select mode belongs to the list
      if (!cal) build();
      else quietly(function () {
        if (cal.view.type !== VIEWS[s.view]) cal.changeView(VIEWS[s.view], s.day);
        else cal.gotoDate(s.day);
        highlight();
      });
      renderDay();
    }
    store("set", s.view);
    if (push) writeUrl(true);
  }

  // ---- rows that left the list (deleted): counts, empty state, saved calendar months ---------
  // A group's rows are the .src-item siblings after its head, up to the next head; rows still
  // fading out (.leaving) are already gone.
  function recount() {
    Array.prototype.forEach.call(els.list.querySelectorAll(".group-head"), function (head) {
      if (!/\d+\s*$/.test(head.textContent)) return; // "Coming up" has no count
      var past = head.tagName === "SUMMARY", holder = past ? head.parentNode : head, n = 0;
      if (past) n = holder.querySelectorAll(".src-item:not(.leaving)").length;
      else for (var e = head.nextElementSibling; e && !/^(H2|DETAILS)$/.test(e.tagName); e = e.nextElementSibling)
        if (e.classList.contains("src-item") && !e.classList.contains("leaving")) n++;
      if (!n) holder.hidden = true;
      else head.textContent = head.textContent.replace(/\d+\s*$/, String(n));
    });
    var empty = els.list.querySelector(".empty-state");
    if (empty) empty.hidden = !!els.list.querySelector(".src-item:not(.leaving)");
  }
  root.addEventListener("rxrowsleft", function () {
    recount();
    months = {}; loaded = {}; chipSig = ""; chips(); // the saved months still list them
    if (cal) cal.refetchEvents();
  });

  // ---- start ---------------------------------------------------------------------------------
  if (!window.FullCalendar) { root.classList.add("no-cal"); return; }
  els.switchBtns.forEach(function (b) {
    b.addEventListener("click", function () {
      var v = b.getAttribute("data-set-view");
      if (v !== state.view) apply({ view: v, day: state.day }, true);
    });
  });
  // The worker answers from its saved events at once and refreshes them behind; when the fresh
  // answer differs it says so, and the month is read again (from the now-updated copy).
  if (navigator.serviceWorker) {
    navigator.serviceWorker.addEventListener("message", function (ev) {
      var m = ev.data && typeof ev.data.events === "string" && /[?&]start=(\d{4}-\d{2})-01(&|$)/.exec(ev.data.events);
      if (!m || !months[m[1]]) return;
      delete months[m[1]]; delete loaded[m[1]];
      if (cal) cal.refetchEvents();
      if (state.view !== "list") renderDay();
    });
  }
  window.addEventListener("popstate", function () {
    if (!window.reeldexPane.isActive(pane)) return; // another tab's page: the shell is showing this one next
    if (history.state && history.state.rxCal) apply(readUrl(), false);
  });
  // shown again (a back/forward step landed here): the address may name another view or day
  pane.addEventListener("reeldex:paneshown", function () {
    // the history entry the shell made for this visit carries no calendar mark yet (popstate needs it)
    if (!(history.state && history.state.rxCal)) history.replaceState(stamp(), "", location.href);
    var want = readUrl();
    if (cal && (want.view !== state.view || want.day !== state.day)) apply(want, false);
  });
  apply(readUrl(), false);
  writeUrl(false);
  requestAnimationFrame(function () { root.setAttribute("data-ready", "1"); });
});
