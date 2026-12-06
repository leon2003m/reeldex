/* Local-only map: MapLibre GL JS + PMTiles basemap served from our own origin. No external
 * requests. Without tiles the map shows the pins on a blank background.
 * Pins, rings, the popup and the phone card are plain HTML (markers), so they survive a basemap
 * swap: theme.js fires `themechange` and the style is replaced with the matching flavour. */
(function () {
  "use strict";
  var ORIGIN = location.origin;
  var root = document.documentElement;
  var COMPACT = window.matchMedia("(max-width: 1023px)");
  var REDUCED = window.matchMedia("(prefers-reduced-motion: reduce)");
  var ATTRIBUTION =
    '<a href="https://protomaps.com" target="_blank" rel="noopener noreferrer">Protomaps</a> ' +
    '&copy; <a href="https://openstreetmap.org/copyright" target="_blank" rel="noopener noreferrer">OpenStreetMap</a>';
  var maps = [];
  var MSG = {};
  try { MSG = JSON.parse(document.body.getAttribute("data-msgs") || "{}"); } catch (e) { MSG = {}; }
  // User Timing marks (first one wins), read by the timing harness; harmless otherwise
  var marked = {};
  function mark(name) {
    if (marked[name]) return;
    marked[name] = 1;
    try { performance.mark(name); } catch (e) { /* ignore */ }
  }
  function msg(key, fallback) { return MSG[key] || fallback; }

  function effective() {
    return window.reeldexTheme ? window.reeldexTheme.effective()
      : (window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
  }
  function token(name, fallback) {
    var v = getComputedStyle(root).getPropertyValue(name).trim();
    return v || fallback;
  }

  var workerEl = document.querySelector("[data-worker-url]");  // versioned URL: cacheable for good
  maplibregl.setWorkerUrl(workerEl ? workerEl.dataset.workerUrl : ORIGIN + "/static/vendor/maplibre-gl-csp-worker.js");
  // Prerendering (Speculation Rules from the other tabs): the page runs hidden, where the browser
  // draws no frames, so MapLibre would wait for the first frame before it loads any tile. Until the
  // tab is actually opened, frames come from a timer: the map loads and draws in the background and
  // opening the tab only shows it. A place saved meanwhile reloads the page once (rare).
  function canon(v) {  // JSON with sorted keys: the page and places.json order theirs differently
    if (Array.isArray(v)) return "[" + v.map(canon).join(",") + "]";
    if (v && typeof v === "object") return "{" + Object.keys(v).sort().map(function (k) { return JSON.stringify(k) + ":" + canon(v[k]); }).join(",") + "}";
    return JSON.stringify(v);
  }
  if (document.prerendering) {
    (function () {
      var raf = window.requestAnimationFrame, caf = window.cancelAnimationFrame, live = {};
      window.requestAnimationFrame = function (cb) {
        var id = setTimeout(function () { delete live[id]; cb(performance.now()); }, 16);
        live[id] = 1;
        return id;
      };
      window.cancelAnimationFrame = function (id) { if (live[id]) { delete live[id]; clearTimeout(id); } else caf.call(window, id); };
      document.addEventListener("prerenderingchange", function () {
        window.requestAnimationFrame = raf;
        window.cancelAnimationFrame = caf;
        var el = document.getElementById("map");
        if (!el || !el.dataset.places || !el.dataset.placesUrl) return;
        fetch(el.dataset.placesUrl, { credentials: "same-origin" }).then(function (r) { return r.json(); }).then(function (now) {
          if (canon(now) !== canon(JSON.parse(el.dataset.places))) location.reload();
        }).catch(function () {});
      }, { once: true });
    })();
  }
  var protocol = new pmtiles.Protocol();
  maplibregl.addProtocol("pmtiles", protocol.tile);

  // The Protomaps flavour restyled to the design tokens (README "Map").
  function flavour(name) {
    var f = Object.assign({}, basemaps.namedFlavor(name));
    var dark = name === "dark";
    var land = token("--bg-map", dark ? "#22211E" : "#F1F0EC");
    var water = dark ? "#1E2A33" : "#CFE0EA";
    var park = dark ? "#252B24" : "#E3EADB";
    var road = dark ? "#3A3833" : "#FFFFFF";
    var casing = dark ? "#2E2D29" : "#E4E2DC";
    var faint = token("--faint", "#8A867F");
    ["background", "earth", "buildings", "pedestrian", "sand", "beach", "industrial", "school",
      "hospital", "zoo", "military", "aerodrome", "glacier", "other"].forEach(function (k) { f[k] = land; });
    f.water = water;
    ["park_a", "park_b", "wood_a", "wood_b", "scrub_a", "scrub_b"].forEach(function (k) { f[k] = park; });
    Object.keys(f).forEach(function (k) {
      if (/^(minor|major|highway|link|other|minor_service|minor_a|minor_b|bridges_(minor|major|highway|link|other))$/.test(k)) f[k] = road;
      else if (/casing/.test(k)) f[k] = casing;
      else if (/_label_halo$|^(subplace|city|state|address)_label_halo$/.test(k)) f[k] = land;
      else if (/(_label|^ocean_label|^country_label)$/.test(k)) f[k] = faint;
    });
    f.railway = casing;
    f.boundaries = casing;
    return f;
  }

  function baseStyle(el) {
    var name = effective();
    var style = {
      version: 8,
      glyphs: ORIGIN + "/static/vendor/fonts/{fontstack}/{range}.pbf",
      sprite: ORIGIN + "/static/vendor/sprites/" + name,
      sources: {},
      layers: [],
    };
    if (el.dataset.tiles === "1") {
      style.sources.protomaps = { type: "vector", url: "pmtiles://" + ORIGIN + el.dataset.tilesUrl, attribution: ATTRIBUTION };
      style.layers = basemaps.layers("protomaps", flavour(name), { lang: "de" })
        .filter(function (l) { return !/^pois/.test(l.id); });
    } else {
      style.layers = [{ id: "bg", type: "background", paint: { "background-color": token("--bg-map", "#F1F0EC") } }];
    }
    return style;
  }

  function mk(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text) n.textContent = text;
    return n;
  }
  function icon(name) { var i = mk("i", "i i-" + name); i.setAttribute("aria-hidden", "true"); return i; }
  function linkBtn(href, text, cls, external) {
    var a = mk("a", "btn " + cls, text);
    a.href = href;
    if (external) { a.target = "_blank"; a.rel = "noopener noreferrer"; a.appendChild(icon("external")); }
    return a;
  }
  function placeMeta(p) {
    var kind = (p.kind_label || p.kind || p.category || "");
    kind = kind.charAt(0).toUpperCase() + kind.slice(1);
    return [kind, p.address].filter(Boolean).join(" · ");
  }

  function failure(el, err) {
    console.error("map init failed", err);
    el.textContent = "";
    var box = mk("div", "map-fail");
    box.appendChild(mk("strong", "", msg("map_failed", "The map could not start.")));
    box.appendChild(mk("div", "", msg("map_needs_webgl", "It needs WebGL (hardware acceleration in the browser).")));
    el.appendChild(box);
  }

  function pinEl(p, extra) {
    var b = mk("button", "pin" + (extra ? " " + extra : ""));
    b.type = "button";
    b.setAttribute("aria-label", p.title);
    if (!extra) b.appendChild(mk("span", "pin-label", p.title));
    return b;
  }
  function ringEl(n, extra) {
    var r = mk("button", "ring" + (extra ? " " + extra : ""));
    r.type = "button";
    r.setAttribute("aria-label", (n === 1 ? msg("one_place", "1 place") : msg("n_places", "{n} places").replace("{n}", n)) + ", " + msg("city_only", "City only"));
    if (!extra) {
      if (COMPACT.matches) r.appendChild(mk("span", "ring-count", String(n)));
      else r.appendChild(mk("span", "ring-chip", (n === 1 ? msg("one_place", "1 place") : msg("n_places", "{n} places").replace("{n}", n)) + " · " + msg("city_only", "City only")));
    }
    return r;
  }

  function init(el) {
    var kind = el.dataset.map;
    if (kind === "small" || kind === "ask") return build(el, null);
    // Every place comes inside the page (data-places), so the map is built at once, on the right view,
    // and loads one set of tiles. Only if that block is missing are the places fetched.
    // Phones fire resize while loading (address bar), so mount() can run again before this returns:
    // a second map in the same container would leave a pin that never moves.
    var inline = null;
    try { inline = JSON.parse(el.dataset.places); } catch (e) { inline = null; }
    if (inline) { build(el, inline); return; }
    el.setAttribute("data-map-pending", "1");
    fetch(el.dataset.placesUrl, { credentials: "same-origin" })
      .then(function (r) { return r.json(); })
      .catch(function () { return null; })
      .then(function (data) { el.removeAttribute("data-map-pending"); build(el, data); });
  }

  function build(el, data) {
    var kind = el.dataset.map;
    var small = kind === "small" || kind === "ask";
    var map, style0;
    var view = { center: [10.4, 51.1], zoom: 4 };
    var cat = el.dataset.category || "";
    var feats = (data && data.features || []).filter(function (f) { return !cat || f.properties.category === cat; });
    var focus = feats.filter(function (f) { return f.properties.id === el.dataset.focus; })[0];
    if (focus) view = { center: focus.geometry.coordinates, zoom: focus.properties.conf === "city" ? 10 : 15 };
    else if (feats.length) view = { bounds: boundsOf(feats.map(function (f) { return f.geometry.coordinates; })),
      fitBoundsOptions: { padding: COMPACT.matches ? 70 : 110, maxZoom: 14 } };
    try {
      map = new maplibregl.Map(Object.assign({
        container: el, style: style0 = baseStyle(el),
        attributionControl: { compact: true },
        interactive: !small, fadeDuration: 0,
        pixelRatio: Math.min(window.devicePixelRatio || 1, 2),  // 2.6x phones: 40% fewer pixels to draw
      }, view));
    } catch (err) { failure(el, err); return; }
    el.setAttribute("data-map-ready", "1");
    mark("rx:ctor");
    if (document.prerendering && !small) prewarm(map, el, style0);
    map.once("render", function () { mark("rx:render"); });
    var snap = window.reeldexMapSnap;
    if (snap && !small) { snap.attach(map); map.once("load", snap.ready); }
    maps.push({ map: map, el: el, flavour: effective() });
    map.on("error", function (e) { console.error("map error", e && e.error && e.error.message); });
    if (kind === "ask") return initAsk(map, el);
    if (small) return initSmall(map, el);
    map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "top-right");
    initLarge(map, el, data);
  }

  // Hidden (prerendering) pages start no workers, so MapLibre cannot parse tiles yet. What can be
  // done now is fetching: the tiles of the start view go through the PMTiles protocol (header,
  // directories and the tile bytes land in the page and the service worker's cache) and the first
  // glyph ranges into the HTTP cache. On activation the worker then finds everything at hand.
  function prewarm(map, el, style) {
    try {
      var z = Math.max(0, Math.min(Math.floor(map.getZoom()), 15)), n = Math.pow(2, z), b = map.getBounds();
      var ty = function (lat) {
        var r = lat * Math.PI / 180;
        return Math.floor((1 - Math.log(Math.tan(r) + 1 / Math.cos(r)) / Math.PI) / 2 * n);
      };
      var clamp = function (v) { return Math.max(0, Math.min(n - 1, v)); };
      var x0 = clamp(Math.floor((b.getWest() + 180) / 360 * n)), x1 = clamp(Math.floor((b.getEast() + 180) / 360 * n));
      var y0 = clamp(ty(Math.min(b.getNorth(), 85))), y1 = clamp(ty(Math.max(b.getSouth(), -85)));
      var base = "pmtiles://" + ORIGIN + el.dataset.tilesUrl, left = 16;
      for (var x = x0; x <= x1; x++) {
        for (var y = y0; y <= y1 && left > 0; y++, left--) {
          protocol.tilev4({ type: "arraybuffer", url: base + "/" + z + "/" + x + "/" + y }, new AbortController()).catch(function () {});
        }
      }
      var seen = {};
      (style.layers || []).forEach(function (l) {
        var f = l.layout && l.layout["text-font"];
        if (!f || seen[f[0]]) return;
        seen[f[0]] = 1;
        fetch(style.glyphs.replace("{fontstack}", encodeURIComponent(f[0])).replace("{range}", "0-255"),
          { credentials: "same-origin" }).catch(function () {});
      });
    } catch (e) { /* only a head start */ }
  }

  function boundsOf(pts) {
    var b = new maplibregl.LngLatBounds();
    pts.forEach(function (p) { b.extend(p); });
    return b;
  }

  function initSmall(map, el) {
    var pts = JSON.parse(el.dataset.points || "[]");
    var coords = pts.map(function (p) { return [p.lon, p.lat]; });
    var seen = {};
    pts.forEach(function (p) {
      var city = p.conf === "city";
      var key = city ? p.lon.toFixed(3) + "," + p.lat.toFixed(3) : "";
      if (city && seen[key]) return;
      seen[key] = true;
      var node = city ? ringEl(1, "mini") : pinEl(p, "mini");
      new maplibregl.Marker({ element: node }).setLngLat([p.lon, p.lat]).addTo(map);
    });
    if (!coords.length) return;
    if (coords.length === 1) {
      map.jumpTo({ center: coords[0], zoom: pts[0].conf === "city" ? 10 : 14 });
    } else {
      map.fitBounds(boundsOf(coords), { padding: 36, maxZoom: 14, duration: 0 });
    }
  }

  // Ask answer: pins carry the answer's numbers, city-only places share one ring per city that
  // lists the numbers it holds ("4–6"). Static map; a pin opens the entry.
  function numberRange(ns) {
    ns = ns.slice().sort(function (a, b) { return a - b; });
    var out = [], i = 0;
    while (i < ns.length) {
      var j = i;
      while (j + 1 < ns.length && ns[j + 1] === ns[j] + 1) j++;
      out.push(j > i + 1 ? ns[i] + "–" + ns[j] : ns.slice(i, j + 1).join(", "));
      i = j + 1;
    }
    return out.join(", ");
  }
  function initAsk(map, el) {
    var pts = JSON.parse(el.dataset.points || "[]");
    var rings = {};
    pts.forEach(function (p) {
      if (p.conf === "city") {
        var key = p.lon.toFixed(3) + "," + p.lat.toFixed(3);
        (rings[key] = rings[key] || { lon: p.lon, lat: p.lat, ns: [] }).ns.push(p.n);
        return;
      }
      var b = mk("button", "pin num", String(p.n));
      b.type = "button";
      b.setAttribute("aria-label", p.n + ". " + p.title);
      b.addEventListener("click", function () { location.href = p.url; });
      new maplibregl.Marker({ element: b }).setLngLat([p.lon, p.lat]).addTo(map);
    });
    Object.keys(rings).forEach(function (k) {
      var r = rings[k];
      var node = mk("span", "ring small");
      node.appendChild(mk("span", "ring-count", numberRange(r.ns)));
      new maplibregl.Marker({ element: node }).setLngLat([r.lon, r.lat]).addTo(map);
    });
    var coords = pts.map(function (p) { return [p.lon, p.lat]; });
    if (!coords.length) return;
    if (coords.length === 1) map.jumpTo({ center: coords[0], zoom: pts[0].conf === "city" ? 10 : 14 });
    else map.fitBounds(boundsOf(coords), { padding: 48, maxZoom: 14, duration: 0 });
  }

  function initLarge(map, el, data) {
    var listEl = document.getElementById("map-list");
    var textIn = document.getElementById("map-text");
    var card = document.getElementById("map-card");
    var pane = el.closest(".panes") || document;  // the app shell keeps a pane per tab: look only in ours
    var P = window.reeldexPane;
    function shownNow() { return !P || P.isActive(pane); }
    var countEl = pane.querySelector(".list-title .count");
    var rows = {};
    var all = [];
    var shown = [];
    var markers = {};   // feature id -> {marker, el, ring}
    var rings = [];     // [{marker, ids}]
    var selected = "";
    var popup = null;
    var focusId = el.dataset.focus || "";
    var category = el.dataset.category || "";
    var pristine = !focusId;  // still on the start view (fit to the places): worth a snapshot

    Array.prototype.forEach.call(listEl.querySelectorAll("a.row[data-id]"), function (a) { rows[a.dataset.id] = a; });

    function byId(id) { return all.filter(function (f) { return f.properties.id === id; })[0]; }

    function scrollRow(id) {
      var r = rows[id];
      if (!r || listEl.scrollHeight <= listEl.clientHeight) return;
      var b = listEl.getBoundingClientRect(), x = r.getBoundingClientRect();
      if (x.top < b.top || x.bottom > b.bottom) listEl.scrollTop += x.top - b.top - (b.height - x.height) / 2;
    }

    function closePopup() {
      if (popup) { var p = popup; popup = null; p.off("close", onPopupClose); p.remove(); }
      card.hidden = true;
      card.textContent = "";
    }
    function onPopupClose() { popup = null; setSelected("", false); }

    function infoNode(p, cardMode) {
      var box = mk("div", cardMode ? "mc-body" : "pop-body");
      var type = mk("div", "pop-type");
      type.appendChild(mk("i", "dot t-place"));
      type.appendChild(mk("span", "", placeMeta(p) || msg("place", "Place")));
      box.appendChild(type);
      box.appendChild(mk("div", cardMode ? "mc-name" : "pop-name", p.title));
      if (p.highlights && p.highlights.length) {
        box.appendChild(mk("div", cardMode ? "mc-hl" : "pop-hl", p.highlights.slice(0, cardMode ? 2 : 4).join(", ")));
      }
      var btns = mk("div", cardMode ? "mc-btns" : "pop-btns");
      btns.appendChild(linkBtn("/entries/" + encodeURIComponent(p.id), cardMode ? msg("open", "Open") : msg("open_entry", "Open entry"), "primary"));
      if (p.maps_url) btns.appendChild(linkBtn(p.maps_url, cardMode ? msg("maps", "Maps") : msg("google_maps", "Google Maps"), "", true));
      box.appendChild(btns);
      return box;
    }
    function photoNode(p, cls) {
      if (p.photo) {
        var img = mk("img", cls);
        img.src = p.photo; img.alt = ""; img.loading = "lazy";
        return img;
      }
      var t = mk("div", cls + " tile t-place", (p.title || "?").charAt(0).toUpperCase());
      t.setAttribute("aria-hidden", "true");
      return t;
    }

    function showInfo(f) {
      closePopup();
      var p = f.properties;
      if (COMPACT.matches) {
        card.textContent = "";
        card.appendChild(photoNode(p, "mc-photo"));
        card.appendChild(infoNode(p, true));
        var x = mk("button", "mc-close", "×");
        x.type = "button"; x.setAttribute("aria-label", msg("close", "Close"));
        x.addEventListener("click", function () { setSelected("", false); });
        card.appendChild(x);
        card.hidden = false;
        return;
      }
      var content = mk("div");
      content.appendChild(photoNode(p, "pop-photo"));
      content.appendChild(infoNode(p, false));
      var city = p.conf === "city";
      popup = new maplibregl.Popup({
        closeButton: false, closeOnClick: false, maxWidth: "288px", className: "rx-popup",
        offset: city ? 78 : 22, anchor: "bottom",
      });
      popup.setLngLat(f.geometry.coordinates).setDOMContent(content).addTo(map);
      popup.on("close", onPopupClose);
    }

    function applySel() {
      Object.keys(markers).forEach(function (k) { markers[k].el.classList.toggle("sel", k === selected); });
      rings.forEach(function (r) { r.el.classList.toggle("sel", r.ids.indexOf(selected) >= 0); });
    }
    function setSelected(id, scroll) {
      var was = selected;
      selected = id;
      Object.keys(rows).forEach(function (k) {
        if (k === id) rows[k].setAttribute("aria-current", "true"); else rows[k].removeAttribute("aria-current");
      });
      if (was !== id && all.length) layout(); else applySel();  // the selected pin leaves its blob
      if (!id) { closePopup(); }
      else if (scroll) scrollRow(id);
    }

    function select(id, fly) {
      var f = byId(id);
      if (!f) return;
      closeList();
      setSelected(id, true);
      showInfo(f);
      var city = f.properties.conf === "city";
      var zoom = Math.max(map.getZoom(), city ? 10 : 14);
      if (fly) pristine = false;
      var h = map.getContainer().clientHeight;
      // room above the pin for the popup (about 330px) or the bottom card
      var pad = COMPACT.matches ? { top: 0, bottom: 150, left: 0, right: 0 } : { top: Math.max(0, Math.min(2 * 360 - h, h - 80)), bottom: 0, left: 0, right: 0 };
      if (fly) map.flyTo({ center: f.geometry.coordinates, zoom: zoom, padding: pad, duration: REDUCED.matches ? 0 : 300, essential: true });
    }

    // Clustering is by screen distance: points closer than CLUSTER_PX at the current zoom merge into
    // one blob with a count. It runs on moveend (not per frame), reuses DOM nodes by key, and only
    // emits markers near the viewport, so a pan or zoom frame only moves the few markers that exist.
    var clusters = {};  // "c:<leader id>" -> {marker, el, ids, count}
    var listPop = null;
    var entered = false;  // the first draw does not animate
    var queued = 0;

    function clusterPx() { return COMPACT.matches ? 46 : 56; }

    // Merge and split motion. A pin that joins a blob travels to it and fades as it arrives; the blob
    // grows in underneath. On a split the pins leave the blob's spot and settle at their own. The
    // marker root's `transform` belongs to MapLibre, but the standalone `translate` property composes
    // on top of it in screen pixels, so travel is a composited translate + opacity animation on the
    // root (Web Animations, no fill once done: the root keeps no leftover state). Reduced motion, the
    // first draw, very many changes at once, or off-screen ends fall back to a plain fade.
    var TRAVEL = 340;       // ms; a little over --dur-slow, a settle rather than a snap
    var MAX_MOVING = 40;    // more simultaneous changes than this just fade
    var EASE_OUT = token("--ease-out", "cubic-bezier(.32, .72, 0, 1)");
    var canWA = typeof Element.prototype.animate === "function";

    function offset(el) {  // where a running travel animation has the root right now
      var t = getComputedStyle(el).translate;
      if (!t || t === "none") return [0, 0];
      var q = t.split(" ");
      return [parseFloat(q[0]) || 0, parseFloat(q[1]) || 0];
    }
    function stop(el) { el.getAnimations().forEach(function (a) { a.cancel(); }); }
    function near(pt) {
      var cv = map.getContainer();
      return pt.x > -60 && pt.y > -60 && pt.x < cv.clientWidth + 60 && pt.y < cv.clientHeight + 60;
    }

    function retire(rec, dest) {
      var m = rec.marker, el = rec.el;
      clearTimeout(rec.pt);
      el.classList.add("gone");
      if (REDUCED.matches) { m.remove(); return; }
      if (dest && canWA) {
        var from = offset(el), here = map.project(m.getLngLat());
        stop(el);
        var anim = el.animate([
          { translate: from[0] + "px " + from[1] + "px", opacity: 1 },
          { opacity: 1, offset: .55 },
          { translate: (dest.x - here.x) + "px " + (dest.y - here.y) + "px", opacity: 0 }
        ], { duration: TRAVEL, easing: EASE_OUT, fill: "forwards" });
        anim.onfinish = function () { m.remove(); };
        setTimeout(function () { m.remove(); }, TRAVEL + 150);
        return;
      }
      el.classList.add("out");
      setTimeout(function () { m.remove(); }, 200);
    }
    // origin: {dx, dy} offset the root starts from (null: just fade in); delay: ms before a blob's
    // disc grows in, so merging pins arrive first.
    function appear(el, origin, delay) {
      if (!entered || REDUCED.matches) return;
      var cluster = el.classList.contains("cluster");
      delay = delay || 0;
      if (canWA) {
        var frames = origin
          ? [{ translate: origin.dx + "px " + origin.dy + "px", opacity: 0 }, { opacity: 1, offset: .3 }, { translate: "0px 0px", opacity: 1 }]
          : [{ opacity: 0 }, { opacity: 1 }];
        el.animate(frames, { duration: origin ? TRAVEL : 150, delay: delay, easing: origin ? EASE_OUT : "linear", fill: "backwards" });
      } else if (!cluster) {
        el.classList.add("mk-in");
        setTimeout(function () { el.classList.remove("mk-in"); }, 260);
      }
      if (cluster) {
        el.style.setProperty("--mk-delay", delay + "ms");
        el.classList.add("mk-grow");
        setTimeout(function () { el.classList.remove("mk-grow"); el.style.removeProperty("--mk-delay"); }, delay + 360);
      }
    }
    function slide(el, dx, dy) {  // a kept blob whose centre moved glides instead of jumping
      if (!canWA || REDUCED.matches || (Math.abs(dx) < 1 && Math.abs(dy) < 1)) return;
      var cur = offset(el);
      stop(el);
      el.animate([{ translate: (cur[0] + dx) + "px " + (cur[1] + dy) + "px" }, { translate: "0px 0px" }],
        { duration: TRAVEL, easing: EASE_OUT });
    }

    function closeList() {
      if (listPop) { var p = listPop; listPop = null; p.remove(); }
    }
    function openList(ids, at) {
      closeList();
      var box = mk("div", "cl-list");
      box.appendChild(mk("div", "cl-head", ids.length === 1 ? msg("one_place", "1 place") : msg("n_places", "{n} places").replace("{n}", ids.length)));
      ids.forEach(function (id) {
        var f = byId(id);
        if (!f) return;
        var b = mk("button", "cl-item", f.properties.title);
        b.type = "button";
        b.addEventListener("click", function (ev) { ev.stopPropagation(); closeList(); select(id, true); });
        box.appendChild(b);
      });
      listPop = new maplibregl.Popup({ closeButton: false, closeOnClick: false, maxWidth: "260px", className: "rx-popup rx-cluster-list", offset: 22, anchor: "bottom" });
      listPop.setLngLat(at).setDOMContent(box).addTo(map);
    }

    function clusterEl(c) {
      var node = mk("button", "cluster");
      node.type = "button";
      node.appendChild(mk("span", "cluster-count"));
      node.addEventListener("click", function (ev) { ev.stopPropagation(); zoomInto(c); });
      return node;
    }
    function paintCluster(c) {
      var n = c.ids.length;
      c.el.firstChild.textContent = String(n);
      c.el.style.setProperty("--d", Math.round(Math.min(54, 30 + 6 * Math.log2(n))) + "px");
      c.el.setAttribute("data-count", String(n));
      c.el.setAttribute("aria-label", msg("n_places", "{n} places").replace("{n}", n));
    }

    // Zoom in just enough for the members to part; if they sit on the same spot no zoom helps,
    // so list them instead.
    function zoomInto(c) {
      closeList();
      var b = boundsOf(c.ids.map(function (id) { return byId(id).geometry.coordinates; }));
      var sw = map.project(b.getSouthWest()), ne = map.project(b.getNorthEast());
      var ext = Math.max(Math.abs(ne.x - sw.x), Math.abs(ne.y - sw.y));
      var dz = ext < 0.01 ? Infinity : Math.log2(clusterPx() * 1.3 / ext);
      var target = map.getZoom() + Math.max(1, dz);
      pristine = false;
      if (target > Math.min(map.getMaxZoom(), 19)) { openList(c.ids, c.marker.getLngLat()); return; }
      map.easeTo({ center: b.getCenter(), zoom: target, duration: REDUCED.matches ? 0 : 450,
        easing: function (t) { return 1 - Math.pow(1 - t, 4); }, essential: true });
    }

    function layout() {
      var R = clusterPx(), pts = [], grid = {};
      shown.forEach(function (f) {
        if (f.properties.conf === "city") return;
        var px = map.project(f.geometry.coordinates);
        pts.push({ f: f, id: f.properties.id, x: px.x, y: px.y, used: false });
      });
      pts.sort(function (a, b) { return a.id < b.id ? -1 : a.id > b.id ? 1 : 0; });
      pts.forEach(function (o) {
        o.cx = Math.floor(o.x / R); o.cy = Math.floor(o.y / R);
        (grid[o.cx + "," + o.cy] = grid[o.cx + "," + o.cy] || []).push(o);
      });
      var cv = map.getContainer(), mx = cv.clientWidth * 0.5, my = cv.clientHeight * 0.5;
      var want = {}, groups = [];
      pts.forEach(function (o) {
        if (o.used) return;
        o.used = true;
        var g = { lead: o, members: [o] };
        if (o.id !== selected) {  // the selected pin never merges, and nothing merges into it
          for (var dx = -1; dx <= 1; dx++) for (var dy = -1; dy <= 1; dy++) {
            (grid[(o.cx + dx) + "," + (o.cy + dy)] || []).forEach(function (q) {
              if (q.used || q.id === selected) return;
              var ex = q.x - o.x, ey = q.y - o.y;
              if (ex * ex + ey * ey < R * R) { q.used = true; g.members.push(q); }
            });
          }
        }
        groups.push(g);
      });
      groups.forEach(function (g) {
        var o = g.lead;
        if (o.x < -mx || o.x > cv.clientWidth + mx || o.y < -my || o.y > cv.clientHeight + my) return;
        if (g.members.length === 1) { want["p:" + o.id] = { single: o.f }; return; }
        var lng = 0, lat = 0;
        g.members.forEach(function (m) { lng += m.f.geometry.coordinates[0]; lat += m.f.geometry.coordinates[1]; });
        want["c:" + o.id] = { ids: g.members.map(function (m) { return m.id; }), at: [lng / g.members.length, lat / g.members.length] };
      });
      // who holds each place now (on screen) and who will after this pass, for the travel below
      var oldOwner = {}, newOwner = {}, moving = 0;
      Object.keys(markers).forEach(function (id) {
        oldOwner[id] = { key: "p:" + id, kind: "p", pos: map.project(markers[id].marker.getLngLat()) };
        if (!want["p:" + id]) moving++;
      });
      Object.keys(clusters).forEach(function (k) {
        var pos = map.project(clusters[k].marker.getLngLat());
        clusters[k].ids.forEach(function (id) { oldOwner[id] = { key: k, kind: "c", pos: pos }; });
        if (!want[k]) moving++;
      });
      Object.keys(want).forEach(function (k) {
        var w = want[k];
        if (w.single) { newOwner[w.single.properties.id] = { key: k, kind: "p", pos: map.project(w.single.geometry.coordinates) }; return; }
        var pos = map.project(w.at);
        w.ids.forEach(function (id) { newOwner[id] = { key: k, kind: "c", pos: pos }; });
        if (!clusters[k]) moving++;
      });
      Object.keys(want).forEach(function (k) { if (want[k].single && !markers[want[k].single.properties.id]) moving++; });
      var travel = entered && !REDUCED.matches && canWA && moving <= MAX_MOVING;
      // the one blob all of these places now belong to (a merge target), or null
      function mergeTarget(ids) {
        var key = null, pos = null;
        for (var i = 0; i < ids.length; i++) {
          var o = newOwner[ids[i]];
          if (!o) continue;
          if (o.kind !== "c" || (key && key !== o.key)) return null;
          key = o.key; pos = o.pos;
        }
        return pos && near(pos) ? pos : null;
      }
      Object.keys(markers).forEach(function (id) {
        if (!want["p:" + id]) {
          var o = newOwner[id];
          retire(markers[id], travel && o && o.kind === "c" && near(o.pos) ? o.pos : null);
          delete markers[id];
        }
      });
      Object.keys(clusters).forEach(function (k) {
        if (!want[k]) { retire(clusters[k], travel ? mergeTarget(clusters[k].ids) : null); delete clusters[k]; }
      });
      // where an arriving marker comes from: the single blob that held all its places, if any
      function origin(ids, to) {
        if (!travel) return null;
        var key = null, pos = null;
        for (var i = 0; i < ids.length; i++) {
          var o = oldOwner[ids[i]];
          if (!o || o.kind !== "c" || (key && key !== o.key)) return null;
          key = o.key; pos = o.pos;
        }
        return pos && near(pos) ? { dx: pos.x - to.x, dy: pos.y - to.y } : null;
      }
      Object.keys(want).forEach(function (k) {
        var w = want[k];
        if (w.single) {
          var p = w.single.properties;
          if (markers[p.id]) return;
          var node = pinEl(p);
          node.addEventListener("click", function (ev) {
            ev.stopPropagation();
            // a selected pin with others on the very same spot: offer the whole group
            if (p.id === selected) {
              var same = shown.filter(function (f) {
                if (f.properties.conf === "city") return false;
                var a = map.project(f.geometry.coordinates), b = map.project(w.single.geometry.coordinates);
                return Math.abs(a.x - b.x) < 4 && Math.abs(a.y - b.y) < 4;
              });
              if (same.length > 1) { openList(same.map(function (f) { return f.properties.id; }), w.single.geometry.coordinates); return; }
            }
            closeList();
            select(p.id, true);
          });
          appear(node, origin([p.id], newOwner[p.id].pos));
          markers[p.id] = { marker: new maplibregl.Marker({ element: node }).setLngLat(w.single.geometry.coordinates).addTo(map), el: node };
          return;
        }
        var c = clusters[k];
        if (!c) {
          c = clusters[k] = { ids: w.ids };
          c.el = clusterEl(c);
          var from = origin(w.ids, map.project(w.at));
          // splitting out of one blob: emerge at once; merging pins: wait for them to arrive
          appear(c.el, from, !from && travel ? Math.round(TRAVEL * 0.55) : 0);
          c.marker = new maplibregl.Marker({ element: c.el }).setLngLat(w.at).addTo(map);
          paintCluster(c);
        } else {
          var changed = c.ids.join() !== w.ids.join();
          var was = map.project(c.marker.getLngLat()), now = map.project(w.at);
          c.ids = w.ids;
          c.marker.setLngLat(w.at);
          if (travel) slide(c.el, was.x - now.x, was.y - now.y);
          // the count waits until the pins have arrived or left
          if (changed && travel) {
            clearTimeout(c.pt);
            c.pt = setTimeout(function () { c.pt = 0; paintCluster(c); }, TRAVEL);
          } else if (changed || !c.pt) { clearTimeout(c.pt); c.pt = 0; paintCluster(c); }
        }
      });
      applySel();
      mark("rx:pins");
    }
    function schedule() {
      if (queued) return;
      queued = requestAnimationFrame(function () { queued = 0; layout(); });
    }

    function drawMarkers() {
      rings.forEach(function (r) { r.marker.remove(); });
      rings = [];
      var groups = {};
      shown.forEach(function (f) {
        var p = f.properties, c = f.geometry.coordinates;
        if (p.conf !== "city") return;
        var key = c[0].toFixed(3) + "," + c[1].toFixed(3);
        (groups[key] = groups[key] || { c: c, ids: [] }).ids.push(p.id);
      });
      Object.keys(groups).forEach(function (k) {
        var g = groups[k];
        var node = ringEl(g.ids.length);
        var ring = { ids: g.ids, el: node };
        node.addEventListener("click", function (ev) {
          ev.stopPropagation();
          // cycle through the places that share this city centre
          var i = g.ids.indexOf(selected);
          select(g.ids[(i + 1) % g.ids.length], true);
        });
        ring.marker = new maplibregl.Marker({ element: node }).setLngLat(g.c).addTo(map);
        rings.push(ring);
      });
      layout();
    }

    function fit() {
      var coords = shown.map(function (f) { return f.geometry.coordinates; });
      if (!coords.length) return;
      map.setPadding({ top: 0, bottom: 0, left: 0, right: 0 });
      pristine = true;
      map.fitBounds(boundsOf(coords), { padding: COMPACT.matches ? 70 : 110, maxZoom: 14, duration: 0 });
    }

    function matches(f, t) {
      var p = f.properties;
      var hay = [p.title, p.summary, p.address, p.kind, p.kind_label, p.category, (p.highlights || []).join(" ")].join(" ").toLowerCase();
      return hay.indexOf(t) !== -1;
    }

    function apply(refit) {
      var t = textIn.value.trim().toLowerCase();
      shown = all.filter(function (f) { return (!category || f.properties.category === category) && (!t || matches(f, t)); });
      var ok = {};
      shown.forEach(function (f) { ok[f.properties.id] = true; });
      Object.keys(rows).forEach(function (k) { rows[k].parentNode.hidden = !ok[k]; });
      if (countEl) countEl.textContent = shown.length === 1 ? msg("one_place", "1 place") : msg("n_places", "{n} places").replace("{n}", shown.length);
      if (selected && !ok[selected]) setSelected("", false);
      drawMarkers();
      if (refit) fit();
    }

    // list: click selects the pin (the link still works with a modifier key or without JS)
    listEl.addEventListener("click", function (ev) {
      var a = ev.target.closest("a.row[data-id]");
      if (!a || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.button) return;
      ev.preventDefault();
      select(a.dataset.id, true);
    });
    listEl.addEventListener("keydown", function (ev) {
      if (ev.key !== "ArrowDown" && ev.key !== "ArrowUp") return;
      var vis = Object.keys(rows).filter(function (k) { return !rows[k].parentNode.hidden; });
      var i = vis.indexOf(selected);
      if (i < 0 && document.activeElement && document.activeElement.dataset) i = vis.indexOf(document.activeElement.dataset.id);
      var n = Math.max(0, Math.min(vis.length - 1, i + (ev.key === "ArrowDown" ? 1 : -1)));
      if (!vis.length) return;
      ev.preventDefault();
      rows[vis[n]].focus();
      select(vis[n], true);
    });
    textIn.addEventListener("input", function () { apply(true); });
    document.getElementById("map-filter").addEventListener("submit", function (e) { e.preventDefault(); });
    map.on("click", function (e) {
      var t = e.originalEvent && e.originalEvent.target;
      if (t && t.closest && t.closest(".pin, .ring, .cluster, .rx-popup")) return;
      closeList();
      if (selected) setSelected("", false);
    });
    document.addEventListener("keydown", function (ev) { if (!shownNow()) return;
      if (ev.key === "Escape" && listPop) closeList();
      if (ev.key === "Escape" && selected && !document.querySelector("details.menu[open]")) setSelected("", false); });
    COMPACT.addEventListener("change", function () { drawMarkers(); if (selected) showInfo(byId(selected)); });

    map.on("moveend", schedule);
    map.on("movestart", function (e) { if (e.originalEvent) pristine = false; });  // a drag, pinch or zoom button
    map.on("idle", function () {
      if (!marked["rx:idle"]) {  // the page is done: background work (app.js whenIdle) may start
        el.setAttribute("data-map-idle", "1");
        document.dispatchEvent(new Event("reeldex:mapidle"));
      }
      mark("rx:idle");
      el.dispatchEvent(new Event("reeldex:settled", { bubbles: true }));  // (the shell puts a pre-built pane to sleep)
      // a pane still hidden (built ahead by the shell) takes its picture once it is shown, so the
      // work does not land on the tab the owner is looking at
      if (shownNow()) snapshot();
    });
    function snapshot() {
      if (pristine && !textIn.value && window.reeldexMapSnap) window.reeldexMapSnap.capture(map, category);
    }

    // Category: switched in place. The list, pins, label and address bar change; the page and the
    // map stay. The menu links are still plain links, so without script they load the filtered page.
    var menuLinks = Array.prototype.slice.call(pane.querySelectorAll("details.catmenu a[data-cat]"));
    var ctxLinks = Array.prototype.slice.call(document.querySelectorAll(".ctx a.ctx-row[href^='/map']"));
    function catOf(href) {
      try { return new URL(href, location.href).searchParams.get("category") || ""; } catch (e) { return ""; }
    }
    function setCategory(next, push) {
      if (next === category) return;
      category = next;
      el.dataset.category = next;
      menuLinks.forEach(function (a) {
        if (a.dataset.cat === next) a.setAttribute("aria-current", "true"); else a.removeAttribute("aria-current");
      });
      ctxLinks.forEach(function (a) {
        if (catOf(a.getAttribute("href")) === next) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
      });
      var cur = menuLinks.filter(function (a) { return a.dataset.cat === next; })[0];
      var sum = pane.querySelector("details.catmenu summary");
      if (sum && cur && sum.firstChild && sum.firstChild.nodeType === 3) sum.firstChild.nodeValue = cur.dataset.label;
      var hid = pane.querySelector("#map-filter input[name=category], form.filter input[name=category]");
      if (hid) hid.value = next;
      Array.prototype.forEach.call(pane.querySelectorAll("p.map-unpinned"), function (p) { p.hidden = p.dataset.cat !== next; });
      var menu = pane.querySelector("details.catmenu");
      if (menu) menu.open = false;
      closeList();
      apply(true);
      if (push) {
        try { history.pushState(Object.assign({}, history.state, { rxCat: next }), "", next ? "/map?category=" + encodeURIComponent(next) : "/map"); } catch (e) { /* ignore */ }
      }
    }
    document.addEventListener("click", function (ev) {
      var a = ev.target.closest && ev.target.closest("details.catmenu a[data-cat], .ctx a.ctx-row[href^='/map']");
      if (!a || !shownNow() || ev.defaultPrevented || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey || ev.button) return;
      var next = a.dataset.cat !== undefined ? a.dataset.cat : catOf(a.getAttribute("href"));
      if (a.matches(".ctx a") && new URL(a.href, location.href).searchParams.has("focus")) return;
      ev.preventDefault();
      setCategory(next, true);
    });
    window.addEventListener("popstate", function () {
      if (shownNow() && location.pathname === "/map") setCategory(new URLSearchParams(location.search).get("category") || "", false);
    });
    // The pane is shown again (app shell): the container has a size again, and the address may name
    // another category (back/forward). After a while the places may have changed: look, and if so
    // let the shell build the pane anew (a place saved meanwhile is rare, so this is rare too).
    var HIDDEN_AT = 0, STALE_MS = 15000;
    pane.addEventListener("reeldex:panehidden", function () { HIDDEN_AT = Date.now(); });
    pane.addEventListener("reeldex:paneshown", function (ev) {
      // (MapLibre sees the container's size come back by itself: it observes it)
      setTimeout(function () { if (shownNow()) snapshot(); }, 1500);
      if (location.pathname === "/map") setCategory(new URLSearchParams(location.search).get("category") || "", false);
      var stale = ev.detail && ev.detail.stale || (HIDDEN_AT ? Date.now() - HIDDEN_AT : 0);
      if (stale > STALE_MS && el.dataset.placesUrl) {
        fetch(el.dataset.placesUrl, { credentials: "same-origin" }).then(function (r) { return r.json(); }).then(function (now) {
          if (!data || canon(now) !== canon(data)) { if (P) P.refresh(pane); else location.reload(); }
        }).catch(function () {});
      }
    });

    if (data) {  // pins do not wait for the basemap to load
      all = data.features;
      apply(true);
      entered = true;
      if (focusId && shown.some(function (f) { return f.properties.id === focusId; })) {
        select(focusId, false);
        var f = byId(focusId);
        map.jumpTo({ center: f.geometry.coordinates, zoom: f.properties.conf === "city" ? 10 : 15 });
        scrollRow(focusId);
      }
    }
  }

  // basemap follows the Appearance setting
  root.addEventListener("themechange", function () {
    maps.forEach(function (m) {
      if (m.flavour === effective()) return;
      m.flavour = effective();
      m.map.setStyle(baseStyle(m.el));
    });
  });

  // Maps the layout hides (the inline answer map on desktop) start once they are shown.
  function visible(el) { return el.offsetWidth > 0 && el.offsetHeight > 0; }
  function mount(root) {
    (root || document).querySelectorAll("[data-map]:not([data-map-ready]):not([data-map-pending])").forEach(function (el) {
      if (el.closest("[data-hold]")) return;  // a pane the shell is still bringing in: it starts it itself
      if (el.dataset.map === "ask" && !visible(el)) return;
      init(el);
    });
  }
  function destroyIn(root) {
    maps = maps.filter(function (m) {
      if (!root.contains(m.el)) return true;
      m.map.remove();
      return false;
    });
  }
  window.reeldexMaps = { mount: mount, destroyIn: destroyIn };
  window.addEventListener("resize", function () { mount(document); });
  // Every pane the shell shows gets its maps started (the Map tab's, an answer's inline map), and
  // a pane that is shown again lets the maps in it see their container's size and start the ones
  // the layout had hidden. A pane the shell throws away frees its maps.
  var P = window.reeldexPane;
  if (P) {
    P.define(function (pane) {
      mount(document);
      pane.addEventListener("reeldex:paneshown", function () {
        maps.forEach(function (m) { if (pane.contains(m.el) && m.el.dataset.map !== "large") m.map.resize(); });
        mount(document);
      });
      pane.addEventListener("reeldex:panedestroy", function () { destroyIn(pane); });
    });
  } else mount(document);
})();
