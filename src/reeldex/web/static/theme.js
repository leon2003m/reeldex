// reeldex appearance toggle. Load in <head> as <script src="/static/theme.js"></script> (no defer) to avoid a flash.
// Stores "system" | "light" | "dark" in localStorage and mirrors it on <html data-theme>.
(function () {
  var KEY = 'reeldex-theme';
  var root = document.documentElement;
  function apply(v) {
    if (v === 'light' || v === 'dark') root.setAttribute('data-theme', v);
    else root.removeAttribute('data-theme');
    document.querySelectorAll('[data-theme-option]').forEach(function (b) {
      b.setAttribute('aria-checked', String(b.getAttribute('data-theme-option') === (v || 'system')));
    });
    // Tell the map to swap its Protomaps flavour.
    root.dispatchEvent(new CustomEvent('themechange', { detail: effective() }));
  }
  function effective() {
    var v = root.getAttribute('data-theme');
    if (v) return v;
    return matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  }
  var saved = null;
  try { saved = localStorage.getItem(KEY); } catch (e) {}
  apply(saved);
  document.addEventListener('DOMContentLoaded', function () {
    apply(saved);
    document.addEventListener('click', function (e) {
      var b = e.target.closest('[data-theme-option]');
      if (!b) return;
      var v = b.getAttribute('data-theme-option');
      try { localStorage.setItem(KEY, v); } catch (e) {}
      saved = v;
      // Cross-fade the colour change where the browser can (not on the map, not with reduced motion).
      var calm = matchMedia('(prefers-reduced-motion: reduce)').matches || document.body.getAttribute('data-view') === 'map';
      if (document.startViewTransition && !calm) {
        root.classList.add('vt-theme');
        var t = document.startViewTransition(function () { apply(v); });
        var done = function () { root.classList.remove('vt-theme'); };
        t.finished.then(done, done);
      } else {
        apply(v);
      }
    });
  });
  matchMedia('(prefers-color-scheme: dark)').addEventListener('change', function () { if (!root.hasAttribute('data-theme')) apply(null); });
  window.reeldexTheme = { effective: effective };
})();
