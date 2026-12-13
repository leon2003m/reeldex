// Ask page. The browser only talks to this origin (POST /ask/send and GET /ask/<id>/stream, text/event-stream replies).
// While the answer streams it shows plain text (textContent); when it is complete the server's
// validated, autoescaped HTML replaces it. This script never turns model text into markup.
// All visible strings come from data-s-* attributes rendered by the template.
window.reeldexPane.define(function (pane) {
  "use strict";
  var root = pane.querySelector("#ask");
  if (!root || typeof fetch !== "function" || !window.TextDecoder) return;
  var S = {
    loading: root.dataset.sLoading, busy: root.dataset.sBusy, error: root.dataset.sError,
    timeout: root.dataset.sTimeout, retry: root.dataset.sRetry, general: root.dataset.sGeneral,
    confirm: root.dataset.sConfirm,
  };
  var thread = pane.querySelector("#ask-thread");
  var scroller = pane.querySelector("#ask-scroll");
  var form = pane.querySelector("#ask-form");
  var input = pane.querySelector("#ask-input");
  var submit = pane.querySelector("#ask-submit");
  var aside = pane.querySelector("#ask-aside-body");
  var titleEl = pane.querySelector("#ask-title");
  var maps = window.reeldexMaps || { mount: function () {}, destroyIn: function () {} };
  var chatId = root.dataset.chat || "";
  var busy = false;
  var lastQuestion = "";
  // a stored question without an answer
  var pending = !!thread.querySelector(".ask-state.error") || !!root.dataset.running;

  function mk(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text) n.textContent = text;
    return n;
  }
  function toEnd() { scroller.scrollTop = scroller.scrollHeight; }
  function setBusy(on) {
    busy = on;
    submit.disabled = on;
    root.classList.toggle("is-busy", on);
  }

  // ---- composer: auto-grow to 6 lines, Enter sends, Shift+Enter adds a line -----------------
  // A hidden field (dictation strip showing, pane hidden) measures 0: never write that down as a height.
  var growW = 0;
  function grow() {
    if (!input.clientWidth) { input.style.height = ""; growW = 0; return; }
    growW = input.clientWidth;
    var cs = getComputedStyle(input);
    var line = parseFloat(cs.lineHeight) || 22;
    var max = line * 6 + parseFloat(cs.paddingTop) + parseFloat(cs.paddingBottom);
    input.style.height = "auto";
    input.style.height = Math.min(input.scrollHeight, max) + "px";
    input.style.overflowY = input.scrollHeight > max ? "auto" : "hidden";
    // the caret sits at the end of what was typed or dictated: keep it in view once the field scrolls
    if (input.scrollHeight > max && input.selectionEnd === input.value.length) input.scrollTop = input.scrollHeight;
  }
  input.addEventListener("input", grow);
  // shown again (dictation strip closed, tab switched back): measure now that it has a width
  if (window.ResizeObserver) new ResizeObserver(function () { if (input.clientWidth !== growW) grow(); }).observe(input);
  pane.addEventListener("reeldex:paneshown", grow);
  input.addEventListener("keydown", function (ev) {
    if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing && ev.keyCode !== 229) {
      ev.preventDefault();
      form.requestSubmit ? form.requestSubmit() : submit.click();
    }
  });
  form.addEventListener("submit", function (ev) {
    ev.preventDefault();
    var text = input.value.trim();
    if (!text || busy) return;
    input.value = "";
    grow();
    // On a phone the keyboard would cover the tab bar for the whole answer: close it after sending.
    if (window.matchMedia && matchMedia("(pointer: coarse)").matches) input.blur();
    send(text, false);
  });

  // ---- one exchange --------------------------------------------------------------------------
  function dropFollowups() {
    Array.prototype.forEach.call(thread.querySelectorAll(".ask-follow"), function (n) { n.remove(); });
  }
  function dropOldMaps() {
    Array.prototype.forEach.call(thread.querySelectorAll(".ask-inline-map"), function (n) {
      maps.destroyIn(n.parentNode);
      n.remove();
    });
  }
  function loadingNode() {
    var box = mk("div", "ask-state loading");
    box.appendChild(mk("p", "ask-loading", S.loading));
    return box;
  }
  function errorNode(kind) {
    var box = mk("div", "ask-state error");
    box.setAttribute("role", "alert");
    box.appendChild(mk("p", "", kind === "busy" ? S.busy : kind === "timeout" ? S.timeout : S.error));
    var b = mk("button", "ask-btn", S.retry);
    b.type = "button";
    b.setAttribute("data-ask-retry", "");
    box.appendChild(b);
    return box;
  }
  function liveNode(parts) {
    var box = mk("article", "ask-msg bot live");
    parts.forEach(function (p) {
      var text = p.text.replace(/\*\*/g, "");
      if (p.kind === "general") {
        var g = mk("div", "ask-general");
        g.appendChild(mk("p", "ask-general-label", S.general));
        g.appendChild(mk("p", "ask-general-text", text));
        box.appendChild(g);
      } else {
        box.appendChild(mk("p", "ask-text", text));
      }
    });
    return box;
  }

  // the filter selects above the composer: {name: value} of the chosen ones, and their texts
  var facets = Array.prototype.slice.call(pane.querySelectorAll("#ask-facets select[data-facet]"));
  function chosen() {
    var f = {}, names = [];
    facets.forEach(function (sel) {
      if (!sel.value) return;
      f[sel.name] = sel.value;
      names.push(sel.options[sel.selectedIndex].getAttribute("data-text") || sel.value);
    });
    return { filters: f, names: names };
  }

  // retry: the server answers the last stored question; again: the question is already on screen
  function send(text, retry, again) {
    var empty = thread.querySelector("#ask-empty, [data-pid=ask-empty]");
    if (empty) empty.remove();
    Array.prototype.forEach.call(thread.querySelectorAll(".ask-state.error"), function (n) { n.remove(); });
    if (!again) {
      var u = mk("div", "ask-msg user enter");
      u.appendChild(mk("p", "", text));
      var names = chosen().names;
      if (names.length) {
        var fl = mk("p", "ask-filters");
        names.forEach(function (n) { fl.appendChild(mk("span", "ask-fchip", n)); });
        u.appendChild(fl);
      }
      thread.appendChild(u);
      lastQuestion = text;
      // The stored "pending" belongs to an earlier question; the server confirms this one with
      // "start". Until then a Try again must send this bubble's text, not retry the old one.
      if (!retry) pending = false;
    }
    dropFollowups();
    var slot = loadingNode();
    thread.appendChild(slot);
    toEnd();
    setBusy(true);
    follow(slot, function (signal) {
      return fetch(root.dataset.sendUrl, {
        method: "POST", credentials: "same-origin", signal: signal,
        headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
        body: JSON.stringify({ text: text, chat_id: chatId, retry: !!retry, filters: chosen().filters }),
      });
    });
  }

  // The answer runs on the server whether or not this page is open. Leaving only ends this
  // subscription; coming back (or the back/forward cache) re-attaches to the running job.
  var current = null;
  window.addEventListener("pagehide", function () { if (current) current.abort(); });
  // The shell keeps this pane (and a running answer's stream) alive while another tab is shown;
  // only a pane it throws away ends the subscription.
  pane.addEventListener("reeldex:panedestroy", function () { if (current) current.abort(); });
  function attach() {
    if (!chatId) { // left before the chat existed: nothing to attach to
      var lone = thread.querySelector(".ask-state.loading");
      if (lone) lone.replaceWith(errorNode("llm"));
      setBusy(false);
      return;
    }
    var slot = thread.querySelector(".ask-msg.live") || thread.querySelector(".ask-state.loading");
    if (!slot) { slot = loadingNode(); thread.appendChild(slot); }
    Array.prototype.forEach.call(thread.querySelectorAll(".ask-state.error"), function (n) { n.remove(); });
    setBusy(true);
    toEnd();
    follow(slot, function (signal) {
      return fetch("/ask/" + encodeURIComponent(chatId) + "/stream", {
        credentials: "same-origin", signal: signal, cache: "no-store",
        headers: { Accept: "text/event-stream" },
      });
    });
  }
  // No job and no stored answer to show: reload the chat once (the server knows what is stored);
  // a second time in a row means there is really nothing, so offer the retry.
  function gone(fail) {
    var key = "ask-reload:" + chatId, last = 0;
    try { last = Number(sessionStorage.getItem(key)) || 0; } catch (e) { last = 0; }
    if (Date.now() - last < 15000) { fail("llm"); return; }
    try { sessionStorage.setItem(key, String(Date.now())); } catch (e) { fail("llm"); return; }
    location.reload();
  }

  function follow(slot, open) {
    if (current) current.abort();
    var ctl = typeof AbortController === "function" ? new AbortController() : null;
    var handle = current = { abort: function () { if (ctl) ctl.abort(); } };
    var finished = false;
    function fail(kind) {
      if (finished) return;
      finished = true;
      slot.replaceWith(errorNode(kind));
      setBusy(false);
      toEnd();
    }
    function showChatMeta(data) {
      if (data.recent_html) {
        Array.prototype.forEach.call(document.querySelectorAll("[data-ask-recent]"), function (n) {
          n.innerHTML = data.recent_html;
        });
      }
      if (data.title && titleEl) titleEl.textContent = data.title;
    }
    function onEvent(name, data) {
      if (name === "start") {
        chatId = data.chat_id;
        pending = true;
        root.dataset.chat = chatId;
        if (window.reeldexPane.isActive(pane)) history.replaceState(history.state, "", "/ask/" + chatId);
        else window.reeldexPane.setUrl(pane, "/ask/" + chatId); // the owner left the tab already
        showChatMeta(data);
      } else if (name === "snap" && data.parts && data.parts.length) {
        var live = liveNode(data.parts);
        slot.replaceWith(live);
        slot = live;
        toEnd();
      } else if (name === "done") {
        finished = true;
        pending = false;
        dropOldMaps();
        var tmp = document.createElement("template");
        tmp.innerHTML = data.message_html;
        var msg = tmp.content.firstElementChild;
        slot.replaceWith(msg);
        maps.destroyIn(aside);
        aside.innerHTML = data.aside_html;
        showChatMeta(data);
        maps.mount(document);
        setBusy(false);
        toEnd();
      } else if (name === "idle") {
        if (!finished) { finished = true; gone(function (k) { finished = false; fail(k); }); }
      } else if (name === "error") {
        fail(data.kind);
      }
    }

    open(ctl ? ctl.signal : undefined).then(function (r) {
      if (!r.ok || !r.body) throw new Error("status " + r.status);
      var reader = r.body.getReader(), dec = new TextDecoder(), buf = "";
      function pump() {
        return reader.read().then(function (res) {
          if (res.done) { if (!finished && current === handle) fail("llm"); return; }
          buf += dec.decode(res.value, { stream: true });
          var i;
          while ((i = buf.indexOf("\n\n")) >= 0) {
            var chunk = buf.slice(0, i);
            buf = buf.slice(i + 2);
            var name = "", data = "";
            chunk.split("\n").forEach(function (line) {
              if (line.indexOf("event:") === 0) name = line.slice(6).trim();
              else if (line.indexOf("data:") === 0) data += line.slice(5).trim();
            });
            if (!name) continue; // ": ping" keep-alive
            try { onEvent(name, JSON.parse(data || "{}")); } catch (e) { console.error("ask event", e); }
          }
          return pump();
        });
      }
      return pump();
    }).catch(function (err) {
      if (err && err.name === "AbortError") return;
      if (current === handle) fail("llm");
    });
  }

  // back/forward cache: the page returns as it was left, possibly mid-answer; the stream is gone,
  // the job is not
  window.addEventListener("pageshow", function (ev) {
    if (ev.persisted && busy) attach();
  });

  // ---- buttons inside the thread: follow-up suggestions and "Try again" ------------------------
  document.addEventListener("click", function (ev) {
    if (!pane.contains(ev.target)) return; // another pane (or one the shell replaced)
    var q = ev.target.closest("[data-ask-q]");
    if (q && !busy) { send(q.getAttribute("data-ask-q"), false); return; }
    if (ev.target.closest("[data-ask-retry]") && !busy && (pending || lastQuestion)) {
      send(lastQuestion, pending, true);
    }
  });
  Array.prototype.forEach.call(pane.querySelectorAll("form[data-ask-delete]"), function (f) {
    f.addEventListener("submit", function (ev) { if (!window.confirm(S.confirm)) ev.preventDefault(); });
  });

  toEnd();
  grow();
  // not while the browser only prerenders this page: the answer stream is attached once it is shown
  if (root.dataset.running) {
    if (window.reeldexWhenShown) window.reeldexWhenShown(attach); else attach();
  }
});
