/*
 * Minütliche Aktualisierung: Bereiche mit [data-autorefresh] und einer id (z. B. die Programmliste)
 * werden jede Minute aus der aktuellen Seite neu geladen – ohne die ganze Seite neu aufzubauen.
 * Der Server liefert dafür fertiges HTML aus dem Cache, das schnell ankommt.
 * Übersprungen wird, wenn der Tab im Hintergrund ist oder der Fokus (z. B. der Fernbedienung) im Bereich steht.
 */
(function () {
  "use strict";
  var INTERVAL = 60000;
  var areas = document.querySelectorAll("[data-autorefresh][id]");
  if (!areas.length || !window.fetch || !window.DOMParser) return;

  function refresh() {
    if (document.hidden) return;
    var active = document.activeElement;
    fetch(location.href, { credentials: "same-origin", headers: { "X-Requested-With": "auto-refresh" } })
      .then(function (r) { return r.ok ? r.text() : null; })
      .then(function (html) {
        if (!html) return;
        var doc = new DOMParser().parseFromString(html, "text/html");
        areas.forEach(function (el) {
          if (active && active !== document.body && el.contains(active)) return;
          var fresh = doc.getElementById(el.id);
          if (fresh && fresh.innerHTML !== el.innerHTML) el.innerHTML = fresh.innerHTML;
        });
      })
      .catch(function () {});
  }

  setInterval(refresh, INTERVAL);
  document.addEventListener("visibilitychange", function () { if (!document.hidden) refresh(); });
})();
