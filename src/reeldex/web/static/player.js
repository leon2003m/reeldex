// The video player on the source page. A chip or link with data-seek moves the player to that
// second; ?t=<seconds> in the address does the same on load (the chips on entry pages link so).
// Without this file the links still go to the original or to the transcript.
(function () {
  "use strict";
  var video = document.querySelector("video[data-player]");
  if (!video) return;

  function seek(t, play) {
    if (!isFinite(t) || t < 0) return;
    var go = function () {
      video.currentTime = t;
      if (play) { var p = video.play(); if (p && p.catch) p.catch(function () {}); }
    };
    if (video.readyState >= 1) go();
    else {
      video.addEventListener("loadedmetadata", go, { once: true });
      video.load();
    }
  }

  document.addEventListener("click", function (ev) {
    var el = ev.target.closest ? ev.target.closest("[data-seek]") : null;
    if (!el || ev.metaKey || ev.ctrlKey || ev.shiftKey) return;
    ev.preventDefault(); // the original link stays the fallback when this script is missing
    seek(parseFloat(el.getAttribute("data-seek")), true);
    video.scrollIntoView({ block: "nearest", behavior: "smooth" });
  });

  var m = /[?&]t=(\d+(?:\.\d+)?)/.exec(location.search);
  if (m) seek(parseFloat(m[1]), false);
})();
