/* The processing card on the Sources and Entries lists. The server renders the card only while
 * jobs of this account are unfinished (and /progress serves the same markup). This script keeps it
 * current: about every 5 s, only while the page is visible and its pane is the one on screen (the
 * app shell keeps the other tabs' panes alive but hidden), and it stops for good once /progress
 * answers with nothing. Whenever a video finished meanwhile the list is refreshed in place (app.js
 * "listrefresh": the greyed placeholder row of that video turns into its real card where it
 * stands), and once more when the card goes. Without a card at page load, nothing runs until a
 * list swap shows unfinished rows (a link that was just sent): then the list refreshes every 5 s
 * until they are done. The markup always comes from the server (same origin, escaped there); this
 * file builds none. One instance per pane. */
window.reeldexPane.define(function (pane) {
  "use strict";
  var card = pane.querySelector("[data-progress]");
  if (typeof fetch !== "function") return;
  if (document.body.classList.contains("is-saved")) return; // an offline copy: nothing to ask
  var EVERY_MS = 5000;
  var timer = 0, busy = false, over = !card, ctl = null, lastDone = card ? stamp(card) : null;
  function on() { return !document.hidden && window.reeldexPane.isActive(pane); }

  function stamp(c) { return c.getAttribute("data-done") + "/" + c.getAttribute("data-open"); }
  function pendingRows() { return pane.querySelectorAll("#list-body .src-item.is-pending:not([data-local])").length; }
  // No card: unfinished rows appear (a link just sent) -> keep refreshing the list until they are done.
  var sweep = 0;
  function watchRows() {
    if (card || sweep || !on() || !pendingRows()) return;
    sweep = setTimeout(function () { sweep = 0; if (on()) document.dispatchEvent(new Event("listrefresh")); }, EVERY_MS);
  }
  document.addEventListener("listswap", watchRows);
  document.addEventListener("visibilitychange", function () { if (on()) watchRows(); });
  pane.addEventListener("reeldex:paneshown", function () { watchRows(); });
  pane.addEventListener("reeldex:panehidden", function () { clearTimeout(sweep); sweep = 0; });
  watchRows();
  if (!card) return;

  function schedule() {
    clearTimeout(timer);
    if (over || !on()) return;
    timer = setTimeout(poll, EVERY_MS);
  }

  function finish() {
    over = true;
    var gone = card;
    // Collapse the card instead of dropping it, so the list below slides up rather than jumping.
    gone.style.height = gone.offsetHeight + "px";
    void gone.offsetHeight;
    gone.classList.add("is-done");
    gone.style.height = "0px";
    setTimeout(function () {
      if (gone.parentNode) gone.parentNode.removeChild(gone);
      document.dispatchEvent(new Event("listrefresh"));
    }, 340);
  }

  function poll() {
    if (busy || over) return;
    busy = true;
    ctl = typeof AbortController === "function" ? new AbortController() : null;
    fetch(card.getAttribute("data-url") || "/progress", {
      credentials: "same-origin", cache: "no-store", headers: { Accept: "text/html" },
      signal: ctl ? ctl.signal : undefined,
    })
      .then(function (r) { if (!r.ok) throw new Error("status " + r.status); return r.text(); })
      .then(function (html) {
        busy = false;
        if (!html.trim()) { finish(); return; }
        var t = document.createElement("template");
        t.innerHTML = html.trim();
        var next = t.content.firstElementChild;
        if (next && next.hasAttribute("data-progress") && card.parentNode) {
          card.parentNode.replaceChild(next, card);
          card = next;
          var done = stamp(card);
          if (done !== lastDone) { lastDone = done; if (on()) document.dispatchEvent(new Event("listrefresh")); } // one more is ready
        }
        schedule();
      })
      .catch(function () { busy = false; schedule(); }); // offline or a hiccup: try again later
  }

  function stop() { clearTimeout(timer); if (ctl) ctl.abort(); busy = false; }
  document.addEventListener("visibilitychange", function () {
    if (over) return;
    if (document.hidden) stop();
    else if (on()) poll(); // back on screen: catch up now
  });
  pane.addEventListener("reeldex:panehidden", function () { if (!over) stop(); });
  pane.addEventListener("reeldex:paneshown", function () { if (!over && on()) poll(); });
  schedule();
});
