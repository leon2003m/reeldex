// Share card: draws the entry on a fixed 1080x1350 canvas (PNG), or prints the HTML card (PDF).
// All text goes through fillText / textContent. Data comes from a same-origin JSON route, and
// the photo is same-origin too, so the canvas is never tainted and toBlob works.
(function () {
  "use strict";
  var W = 1080, H = 1350, PAD = 72, PHOTO_H = 520, BOTTOM = H - 130;
  var FONT = 'system-ui, -apple-system, "Segoe UI", Roboto, sans-serif';
  var C = { bg: "#fffdf8", fg: "#1f2430", mute: "#6b7280", acc: "#2563eb", line: "#e7e2d6",
            chipBg: "#eef2ff", chipFg: "#1e40af" };
  var png = document.getElementById("card-png");
  if (!png) return;
  var share = document.getElementById("card-share");
  var status = document.getElementById("card-status");
  var T = png.dataset;
  var blob = null, name = "reeldex-card.png";

  function say(t) { status.textContent = t || ""; }
  function more(n) { return String(T.more || "+{n} more").replace("{n}", n); }

  function ell(ctx, t, maxW) { // shorten to maxW, ending in an ellipsis
    t = String(t);
    var had = /…$/.test(t); // an ellipsis the caller put there stays
    t = t.replace(/\s*…$/, "");
    if (ctx.measureText(had ? t + "…" : t).width <= maxW) return had ? t + "…" : t;
    while (t.length > 1 && ctx.measureText(t + "…").width > maxW) t = t.slice(0, -1);
    return t.replace(/\s+$/, "") + "…";
  }

  function wrap(ctx, text, maxW) {
    var out = [];
    String(text).split(/\n+/).forEach(function (para) {
      var line = "";
      para.split(/\s+/).filter(Boolean).forEach(function (word) {
        while (ctx.measureText(word).width > maxW) { // break very long words
          var n = word.length;
          while (n > 1 && ctx.measureText(word.slice(0, n)).width > maxW) n--;
          if (line) { out.push(line); line = ""; }
          out.push(word.slice(0, n)); word = word.slice(n);
        }
        var t = line ? line + " " + word : word;
        if (line && ctx.measureText(t).width > maxW) { out.push(line); line = word; } else line = t;
      });
      if (line) out.push(line);
    });
    return out;
  }
  function limited(ctx, text, maxW, max) {
    var ls = wrap(ctx, text, maxW);
    if (ls.length > max) { ls = ls.slice(0, max); ls[max - 1] = ell(ctx, ls[max - 1] + " …", maxW); }
    return ls;
  }
  function pill(ctx, x, y, w, h) {
    var r = h / 2;
    ctx.beginPath(); ctx.moveTo(x + r, y); ctx.arcTo(x + w, y, x + w, y + h, r);
    ctx.arcTo(x + w, y + h, x, y + h, r); ctx.arcTo(x, y + h, x, y, r); ctx.arcTo(x, y, x + w, y, r);
    ctx.closePath();
  }

  function loadImage(src) {
    return new Promise(function (resolve) {
      if (!src) return resolve(null);
      var im = new Image();
      im.onload = function () { resolve(im); };
      im.onerror = function () { resolve(null); };
      im.src = src;
    });
  }

  function recipeBody(ctx, d, y, maxW) {
    function head(t) {
      ctx.font = "700 26px " + FONT; ctx.fillStyle = C.acc;
      y += 52; ctx.fillText(t.toUpperCase(), PAD, y); y += 8;
    }
    if (d.ingredients.length && y + 120 < BOTTOM) {
      head(T.ingredients || "Ingredients");
      var colW = (maxW - 30) / 2;
      var room = Math.floor((BOTTOM - y - (d.steps.length ? 200 : 0)) / 40);
      var per = Math.max(2, Math.min(Math.ceil(d.ingredients.length / 2), room));
      ctx.font = "400 28px " + FONT; ctx.fillStyle = C.fg;
      for (var i = 0; i < d.ingredients.length && i < per * 2; i++) {
        var it = d.ingredients[i], cx = PAD + (i < per ? 0 : colW + 30), cy = y + 40 * ((i % per) + 1);
        var last = i === per * 2 - 1 && d.ingredients.length > per * 2;
        var txt = last ? more(d.ingredients.length - i) : (it.amount ? it.amount + " " : "") + it.item;
        ctx.fillText(ell(ctx, txt, colW), cx, cy);
      }
      y += 40 * Math.min(per, d.ingredients.length) + 8;
    }
    if (d.steps.length && y + 100 < BOTTOM) {
      head(T.steps || "Steps");
      ctx.font = "400 28px " + FONT;
      for (var k = 0; k < d.steps.length; k++) {
        var ls = limited(ctx, d.steps[k], maxW - 50, 2);
        var left = d.steps.length - k - 1;
        if (y + 40 * ls.length + 14 + (left ? 44 : 0) > BOTTOM) {
          ctx.fillStyle = C.mute; ctx.fillText(more(d.steps.length - k), PAD, y + 40);
          break;
        }
        ctx.fillStyle = C.acc; ctx.fillText((k + 1) + ".", PAD, y + 40);
        ctx.fillStyle = C.fg;
        ls.forEach(function (l, j) { ctx.fillText(l, PAD + 50, y + 40 * (j + 1)); });
        y += 40 * ls.length + 10;
      }
    }
    return y;
  }

  function render(d, img) {
    var recipe = d.ingredients.length || d.steps.length;
    var PH = recipe ? 280 : PHOTO_H; // recipes trade photo height for room to list the food
    var cv = document.createElement("canvas");
    cv.width = W; cv.height = H;
    var ctx = cv.getContext("2d");
    ctx.fillStyle = C.bg; ctx.fillRect(0, 0, W, H);
    if (img) { // cover-crop the photo
      var s = Math.max(W / img.width, PH / img.height), w = img.width * s, h = img.height * s;
      ctx.save(); ctx.beginPath(); ctx.rect(0, 0, W, PH); ctx.clip();
      ctx.drawImage(img, (W - w) / 2, (PH - h) / 2, w, h); ctx.restore();
    } else {
      var g = ctx.createLinearGradient(0, 0, W, PH);
      g.addColorStop(0, "#2563eb"); g.addColorStop(1, "#7c3aed");
      ctx.fillStyle = g; ctx.fillRect(0, 0, W, PH);
    }
    var y = PH + 70, maxW = W - 2 * PAD;
    ctx.font = "700 26px " + FONT;
    var badge = d.type.toUpperCase(), bw = ctx.measureText(badge).width + 40;
    ctx.fillStyle = C.acc; pill(ctx, PAD, y - 34, bw, 46); ctx.fill();
    ctx.fillStyle = "#fff"; ctx.fillText(badge, PAD + 20, y);
    ctx.font = "400 28px " + FONT; ctx.fillStyle = C.mute;
    var meta = [d.kind, d.category].filter(Boolean).join("  ·  ");
    if (meta) ctx.fillText(ell(ctx, meta, maxW - bw - 24), PAD + bw + 24, y);
    y += 30;
    ctx.font = "800 64px " + FONT; ctx.fillStyle = C.fg;
    limited(ctx, d.title, maxW, 3).forEach(function (l) { y += 74; ctx.fillText(l, PAD, y); });
    y += 16;
    ctx.font = "400 30px " + FONT; ctx.fillStyle = C.mute;
    [d.where, d.servings ? (T.servings || "Servings") + ": " + d.servings : ""].forEach(function (t) {
      if (t) { y += 42; ctx.fillText(ell(ctx, t, maxW), PAD, y); }
    });
    if (d.summary) {
      ctx.font = "400 32px " + FONT; ctx.fillStyle = C.fg; y += 20;
      limited(ctx, d.summary, maxW, recipe ? 2 : 7).forEach(function (l) { y += 46; ctx.fillText(l, PAD, y); });
    }
    if (d.highlights.length) { // chips, at most 3 rows
      ctx.font = "400 27px " + FONT; y += 30;
      var x = PAD, row = 0;
      for (var i = 0; i < d.highlights.length; i++) {
        var t = ell(ctx, d.highlights[i], maxW - 40), cw = ctx.measureText(t).width + 40;
        if (x + cw > W - PAD) { x = PAD; row++; }
        if (row >= 3 || y + 56 * row + 44 > BOTTOM) break;
        ctx.fillStyle = C.chipBg; pill(ctx, x, y + row * 56, cw, 44); ctx.fill();
        ctx.fillStyle = C.chipFg; ctx.fillText(t, x + 20, y + row * 56 + 31);
        x += cw + 12;
      }
      y += Math.min(row, 2) * 56 + 56;
    }
    if (recipe) recipeBody(ctx, d, y, maxW);
    ctx.strokeStyle = C.line; ctx.lineWidth = 2;
    ctx.beginPath(); ctx.moveTo(PAD, H - 108); ctx.lineTo(W - PAD, H - 108); ctx.stroke();
    ctx.font = "400 28px " + FONT; ctx.fillStyle = C.mute;
    ctx.fillText(ell(ctx, [d.author, d.platform].filter(Boolean).join("  ·  "), maxW - 220), PAD, H - 56);
    ctx.font = "800 34px " + FONT; ctx.fillStyle = C.acc; ctx.textAlign = "right";
    ctx.fillText("reeldex", W - PAD, H - 54); ctx.textAlign = "left";
    return cv;
  }

  function make() {
    if (blob) return Promise.resolve(blob);
    say(T.rendering || "");
    return fetch(T.json, { credentials: "same-origin" })
      .then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); })
      .then(function (d) {
        var slug = String(d.title).toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
        name = "reeldex-" + (slug.slice(0, 40) || "card") + ".png";
        return loadImage(d.photo).then(function (img) { return render(d, img); });
      })
      .then(function (cv) {
        return new Promise(function (res, rej) {
          cv.toBlob(function (b) { if (b) res(b); else rej(new Error("toBlob")); }, "image/png");
        });
      })
      .then(function (b) { blob = b; say(""); return b; });
  }
  function fail(e) { say(T.failed || ""); if (window.console) console.error(e); }

  png.addEventListener("click", function () {
    make().then(function (b) {
      var a = document.createElement("a");
      a.href = URL.createObjectURL(b); a.download = name;
      document.body.appendChild(a); a.click(); a.remove();
      setTimeout(function () { URL.revokeObjectURL(a.href); }, 10000);
    }).catch(fail);
  });
  document.getElementById("card-print").addEventListener("click", function () { window.print(); });

  if (share && navigator.canShare && navigator.share) {
    try {
      var probe = new File([new Blob(["x"], { type: "image/png" })], "x.png", { type: "image/png" });
      if (navigator.canShare({ files: [probe] })) share.hidden = false;
    } catch (e) { /* no file sharing here */ }
    share.addEventListener("click", function () {
      make().then(function (b) {
        return navigator.share({ files: [new File([b], name, { type: "image/png" })] });
      }).catch(function (e) { if (!e || e.name !== "AbortError") fail(e); });
    });
  }
})();
