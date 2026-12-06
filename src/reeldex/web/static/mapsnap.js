/* Map snapshot: the last picture of the map, shown the moment the page is parsed, so opening the
 * Map tab never starts with an empty area while MapLibre boots and loads tiles.
 *
 * Stored on this device only (localStorage, a JPEG data URL; img-src allows data:). The key is the
 * account, the container size (so the picture is pixel-exact), the theme and the category.
 * Only the map in its start view is stored (fit to all places of the category, no text filter, no
 * pin selected, never panned), because that is the view the next open starts on: the picture
 * then sits exactly where the live map will be, and fading it out shows no jump. If places were
 * added since, the live view differs a little and the picture just cross-fades into it.
 *
 * This script runs right after the map container, before the (large) map library, and only reads.
 * map.js calls attach() once the map exists, ready() when it has loaded its tiles and capture()
 * when it is idle in its start view. Nothing here is needed for the map to work. */
(function () {
  "use strict";
  var PREFIX = "rx.msnap:", INDEX = "rx.msnap.idx", KEEP = 6;
  var el = document.getElementById("map") || document.querySelector('[data-pid="map"]');  // (the shell may bring the pane in parked)
  if (!el || el.dataset.map !== "large" || el.dataset.tiles !== "1") return;
  var img = null, saved = {};

  function theme() {
    return window.reeldexTheme ? window.reeldexTheme.effective()
      : (window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
  }
  function key(category) {
    var w = el.clientWidth, h = el.clientHeight;
    if (!w || !h) return null;
    return PREFIX + (el.dataset.snapNs || "") + ":" + w + "x" + h + ":" + theme() + ":" + (category || "");
  }
  function get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }
  function put(k, v) {
    try {
      var idx = JSON.parse(localStorage.getItem(INDEX) || "[]").filter(function (x) { return x !== k; });
      idx.push(k);
      while (idx.length > KEEP) localStorage.removeItem(idx.shift());
      localStorage.setItem(k, v);
      localStorage.setItem(INDEX, JSON.stringify(idx));
    } catch (e) { /* full or blocked: the map just starts without a picture */ }
  }

  // show: not with a focused place (that start view is a close-up, not the stored one)
  var url = el.dataset.focus ? null : get(key(el.dataset.category));
  if (url) {
    img = new Image();
    img.className = "map-snap";
    img.alt = "";
    img.setAttribute("aria-hidden", "true");
    img.decoding = "sync";
    img.width = el.clientWidth;
    img.height = el.clientHeight;
    img.src = url;
    el.appendChild(img);
    try { performance.mark("rx:snap"); } catch (e) { /* ignore */ }
  }

  function drop() {
    if (!img) return;
    var n = img;
    img = null;
    n.classList.add("out");
    var gone = function () { if (n.parentNode) n.parentNode.removeChild(n); };
    n.addEventListener("transitionend", gone);
    setTimeout(gone, 600);
  }

  window.reeldexMapSnap = {
    // keep the picture above the map's canvas and below its pins
    attach: function (map) {
      if (!img) return;
      var cv = map.getCanvas();
      cv.parentNode.insertBefore(img, cv.nextSibling);
      setTimeout(drop, 8000);  // never stay if the map cannot finish
    },
    ready: drop,
    // the map in its start view is idle: remember it (once per key and page load)
    capture: function (map, category) {
      var k = key(category);
      if (!k || saved[k] || !map.getCanvas().width) return;
      saved[k] = true;
      var shot = null;
      map.once("render", function () {  // the drawing buffer is only readable during the frame
        var c = map.getCanvas();
        shot = document.createElement("canvas");
        shot.width = c.width; shot.height = c.height;
        shot.getContext("2d").drawImage(c, 0, 0);
      });
      map.triggerRepaint();
      setTimeout(function () {
        if (!shot) { saved[k] = false; return; }
        var run = function () { try { put(k, shot.toDataURL("image/jpeg", 0.62)); } catch (e) { /* ignore */ } };
        if (window.requestIdleCallback) requestIdleCallback(run, { timeout: 2000 }); else run();
      }, 120);
    },
  };
})();
