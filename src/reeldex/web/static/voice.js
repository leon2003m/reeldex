// Dictation: record in the browser, have our own server transcribe it, put the text into the field.
// Nothing leaves this origin (POST /voice/transcribe); the Web Speech API is deliberately not used
// because it sends audio to a third party. The audio is only ever in memory, here and on the server.
// Nothing is saved or sent to the assistant: the text lands in the field and the owner presses the
// normal Save / Send. All visible strings come from data-msgs on <body> (rendered by base.html).
(function () {
  "use strict";
  var MSG = {};
  try { MSG = JSON.parse(document.body.getAttribute("data-msgs") || "{}"); } catch (e) { MSG = {}; }
  var URL_ = "/voice/transcribe";
  var MAX_SECONDS = 180;   // auto-stop; the server accepts a few MB, this keeps clips short
  var MIN_BYTES = 400;     // anything smaller is an empty recording
  var TYPES = ["audio/webm;codecs=opus", "audio/mp4", "audio/ogg;codecs=opus", "audio/webm"];

  var canRecord = !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia &&
    window.MediaRecorder && window.fetch && window.Blob && window.isSecureContext !== false);
  var controls = [];
  if (!canRecord) return; // the buttons stay hidden
  var active = null;      // the one controller that is recording or transcribing

  function pickType() {
    for (var i = 0; i < TYPES.length; i++) {
      try { if (MediaRecorder.isTypeSupported(TYPES[i])) return TYPES[i]; } catch (e) { /* next */ }
    }
    return ""; // let the browser choose (iOS Safari: mp4)
  }
  function clock(s) { return Math.floor(s / 60) + ":" + ("0" + (s % 60)).slice(-2); }

  function setup(box) {
    var field = document.getElementById(box.getAttribute("data-voice"));
    var toggle = box.querySelector("[data-voice-toggle]");
    var cancel = box.querySelector("[data-voice-cancel]");
    var timeEl = box.querySelector("[data-voice-time]");
    var wave = box.querySelector("[data-voice-wave]");
    var level = box.querySelector("[data-voice-level]");
    var host = box.closest("form");
    var msg = document.querySelector('[data-voice-msg="' + box.getAttribute("data-voice") + '"]');
    if (!field || !toggle || !cancel) return;

    var state = "idle";   // idle | rec | wait
    var rec = null, stream = null, actx = null, analyser = null, meter = 0, track = null, stepAt = 0, smooth = 0, bars = [], levels = [], chunks = [], tick = 0, t0 = 0, dropped = false, ctl = null;

    function say(text, isErr) {
      if (!msg) return;
      msg.textContent = text || "";
      msg.classList.toggle("err", !!isErr);
    }
    function clearMsg() { if (msg && msg.textContent !== MSG.v_offline) say(""); }
    function label(text) { toggle.setAttribute("aria-label", text); toggle.title = text; }
    function paint() {
      var online = navigator.onLine !== false;
      box.hidden = false;
      var busy = state !== "idle";
      box.classList.toggle("is-rec", state === "rec");
      box.classList.toggle("is-wait", state === "wait");
      if (host) host.classList.toggle("is-voice", busy);
      toggle.setAttribute("aria-busy", state === "wait" ? "true" : "false");
      cancel.hidden = !busy;
      wave.hidden = !busy;
      timeEl.hidden = !busy;
      cancel.setAttribute("aria-label", MSG.v_cancel || "");
      cancel.title = MSG.v_cancel || "";
      var i = toggle.querySelector(".i");
      if (i) i.className = "i " + (busy ? "i-check" : "i-mic");
      if (state === "rec") label(MSG.v_stop || "");
      else if (state === "wait") label(MSG.v_wait || "");
      else label(online ? (MSG.v_start || "") : (MSG.v_offline || ""));
      toggle.disabled = state === "wait" || (state === "idle" && (!online || (active && active !== api)));
      timeEl.textContent = state === "rec" ? clock(Math.floor((Date.now() - t0) / 1000)) :
        (state === "wait" ? (MSG.v_wait || "") : "");
      if (state === "idle" && !online) say(MSG.v_offline, false);
      else if (state === "idle" && msg && msg.textContent === MSG.v_offline) say("");
    }

    // Live level bars from the real microphone (Web Audio on the same stream; nothing is played).
    var calm = window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)");
    var BAR_PITCH = 6, BAR_STEP_MS = 70; // px per bar (.voice-bar plus gap), ms per bar
    function buildBars() {
      if (!track) { track = document.createElement("span"); track.className = "voice-track"; wave.insertBefore(track, level); }
      track.textContent = "";
      bars = []; levels = []; smooth = 0;
      var n = Math.max(12, Math.min(160, Math.ceil(wave.clientWidth / BAR_PITCH) + 1)); // one more, sliding in on the right
      for (var k = 0; k < n; k++) {
        var b = document.createElement("span");
        b.className = "voice-bar";
        b.style.animationDelay = (k * 60 % 1400) + "ms";
        track.appendChild(b);
        bars.push(b); levels.push(0);
      }
    }
    function draw() {
      var data = null, lv = 0;
      if (analyser) {
        data = new Uint8Array(analyser.fftSize);
        analyser.getByteTimeDomainData(data);
        var sum = 0;
        for (var k = 0; k < data.length; k++) { var d = (data[k] - 128) / 128; sum += d * d; }
        lv = Math.min(1, Math.pow(Math.sqrt(sum / data.length) * 6, 0.7)); // normal speech reaches well up the bar, the room stays low
        smooth += (lv - smooth) * (lv > smooth ? 0.7 : 0.4); // quick up, softer down: no flicker
        lv = smooth;
      }
      if (calm && calm.matches) { level.style.transform = "scaleX(" + Math.max(0.04, lv).toFixed(2) + ")"; return; }
      levels.push(lv); levels.shift();
      for (var j = 0; j < bars.length; j++) bars[j].style.transform = "scaleY(" + Math.max(0.12, levels[j]).toFixed(2) + ")";
    }
    function startMeter(s) {
      buildBars();
      try {
        var AC = window.AudioContext || window.webkitAudioContext;
        if (!AC) return;
        actx = new AC();
        analyser = actx.createAnalyser();
        analyser.fftSize = 2048; // about one bar's worth of sound, so nothing between two bars is missed
        actx.createMediaStreamSource(s).connect(analyser);
        if (actx.state === "suspended" && actx.resume) actx.resume();
      } catch (e) { analyser = null; }
      stepAt = 0;
      meter = requestAnimationFrame(frame);
    }
    // The bars change once per step, but the row slides on every display frame, in real time, so the
    // speed is the same at 60 and 120 Hz and a late frame cannot make it jump.
    function frame(now) {
      meter = requestAnimationFrame(frame);
      if (!stepAt) { stepAt = now; draw(); }
      if (now - stepAt >= BAR_STEP_MS) {
        stepAt = now - stepAt > BAR_STEP_MS * 4 ? now : stepAt + BAR_STEP_MS; // back from the background
        draw();
      }
      if (calm && calm.matches) return;
      track.style.transform = "translate3d(" + (-Math.min(1, (now - stepAt) / BAR_STEP_MS) * BAR_PITCH).toFixed(2) + "px,0,0)";
    }
    function stopMeter() {
      cancelAnimationFrame(meter); meter = 0;
      if (track) track.style.transform = "";
      analyser = null;
      if (actx) { try { actx.close(); } catch (e) { /* already closed */ } }
      actx = null;
      for (var k = 0; k < bars.length; k++) bars[k].style.transform = "";
      level.style.transform = "";
    }
    function release() {
      clearInterval(tick); tick = 0;
      stopMeter();
      if (stream) stream.getTracks().forEach(function (t) { t.stop(); });
      stream = null; rec = null;
    }
    function finish() {
      state = "idle"; active = null; ctl = null;
      controls.forEach(function (c) { if (c.api) c.api.paint(); });
    }

    function insert(text) {
      var max = field.maxLength > 0 ? field.maxLength : 1e9;
      var s = typeof field.selectionStart === "number" ? field.selectionStart : field.value.length;
      var e = typeof field.selectionEnd === "number" ? field.selectionEnd : s;
      var v = field.value;
      if (text && s > 0 && !/\s$/.test(v.slice(0, s))) text = " " + text;
      if (text && e < v.length && !/^\s/.test(v.slice(e))) text += " ";
      var room = max - (v.length - (e - s));
      var cut = text.length > room;
      if (cut) text = text.slice(0, Math.max(room, 0));
      if (!text) { say(cut ? MSG.v_full : "", cut); return; }
      field.setRangeText(text, s, e, "end");
      field.dispatchEvent(new Event("input", { bubbles: true })); // the Ask box grows with it
      field.focus();
      say(cut ? MSG.v_full : "", cut);
    }

    function send(blob) {
      state = "wait"; paint();
      ctl = window.AbortController ? new AbortController() : null;
      var timer = setTimeout(function () { if (ctl) ctl.abort(); }, 90000);
      var type = (blob.type || "audio/webm").split(";")[0];
      fetch(URL_, {
        method: "POST", body: blob, credentials: "same-origin",
        headers: { "Content-Type": type, "Accept": "application/json" },
        signal: ctl ? ctl.signal : undefined,
      }).then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (j) { return { ok: r.ok, j: j }; });
      }).then(function (res) {
        if (dropped) return;
        if (res.ok && res.j.ok) {
          if (res.j.text) { say(""); insert(res.j.text); } else say(MSG.v_empty, false);
        } else say(res.j.error || MSG.v_failed, true);
      }).catch(function () {
        if (!dropped) say(MSG.v_failed, true);
      }).then(function () { clearTimeout(timer); dropped = false; finish(); });
    }

    function stop(keep) {
      if (state !== "rec" || !rec) return;
      dropped = !keep;
      try { rec.stop(); } catch (e) { release(); finish(); }
    }

    function start() {
      if (state !== "idle" || active) return;
      say("");
      active = api;
      navigator.mediaDevices.getUserMedia({ audio: true }).then(function (s) {
        if (active !== api) { s.getTracks().forEach(function (t) { t.stop(); }); return; }
        stream = s; chunks = []; dropped = false;
        var type = pickType();
        try { rec = type ? new MediaRecorder(s, { mimeType: type, audioBitsPerSecond: 32000 }) : new MediaRecorder(s); }
        catch (e) { release(); say(MSG.v_recfail, true); finish(); return; }
        rec.ondataavailable = function (ev) { if (ev.data && ev.data.size) chunks.push(ev.data); };
        rec.onerror = function () { release(); say(MSG.v_recfail, true); finish(); };
        rec.onstop = function () {
          var secs = (Date.now() - t0) / 1000;
          var blob = new Blob(chunks, { type: (rec && rec.mimeType) || type || "audio/webm" });
          release();
          if (dropped) { dropped = false; finish(); return; }
          if (blob.size < MIN_BYTES || secs < 0.4) { say(MSG.v_empty, false); finish(); return; }
          send(blob);
        };
        t0 = Date.now();
        rec.start(1000);
        state = "rec"; paint();
        startMeter(s);
        tick = setInterval(function () {
          var secs = Math.floor((Date.now() - t0) / 1000);
          if (secs >= MAX_SECONDS) { say(MSG.v_limit, false); stop(true); return; }
          timeEl.textContent = clock(secs);
        }, 250);
      }).catch(function (err) {
        var name = err && err.name;
        if (name === "NotFoundError" || name === "OverconstrainedError" || name === "DevicesNotFoundError") say(MSG.v_nomic, true);
        else if (name === "NotAllowedError" || name === "SecurityError" || name === "PermissionDeniedError") say(MSG.v_denied, true);
        else say(MSG.v_recfail, true);
        finish();
      });
      paint();
    }

    // abort whatever is going on (page hidden, form sent): the typed text is never touched
    function abort() {
      if (state === "rec") stop(false);
      else if (state === "wait") { dropped = true; if (ctl) ctl.abort(); }
      else if (active === api) finish();
    }

    toggle.addEventListener("click", function () {
      if (state === "rec") stop(true); else if (state === "idle") start();
    });
    cancel.addEventListener("click", function () { abort(); say(""); });
    if (field.form) field.form.addEventListener("submit", function () { abort(); clearMsg(); });
    // The note ("no speech heard") is about the last recording: once the person edits the text it is stale.
    // insert() dispatches a synthetic input event itself (isTrusted false); it sets its own message after.
    field.addEventListener("input", function (ev) { if (ev.isTrusted !== false) clearMsg(); });

    var api = { paint: paint, abort: abort };
    box.api = api;
    paint();
  }

  // one set of controls per pane (the shell keeps a pane for each main tab)
  var fresh = function (pane) {
    var found = Array.prototype.slice.call(pane.querySelectorAll("[data-voice]"));
    found.forEach(function (c) { controls.push(c); setup(c); });
    pane.addEventListener("reeldex:panehidden", function () { found.forEach(function (c) { if (c.api) c.api.abort(); }); });
  };
  if (window.reeldexPane) window.reeldexPane.define(fresh); else fresh(document);
  window.addEventListener("online", function () { controls.forEach(function (c) { if (c.api) c.api.paint(); }); });
  window.addEventListener("offline", function () { controls.forEach(function (c) { if (c.api) c.api.paint(); }); });
  window.addEventListener("pagehide", function () { controls.forEach(function (c) { if (c.api) c.api.abort(); }); });
})();
