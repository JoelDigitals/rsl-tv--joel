/*
 * Werbespots in der Mediathek für Player mit [data-werbung] (YouTube- und Datei-Player).
 * Sendungen im RSL-Studio-Player bringen ihre Werbung selbst mit und brauchen dieses Skript nicht.
 *  - ein Spot vor dem Start, danach alle 30 Minuten eine Pause mit 2–5 Minuten Werbung (wie im Studio-Player)
 *  - jeder Spot höchstens einmal je Wiedergabe, solange noch andere übrig sind
 *  - Fehler und Hänger überspringen den Spot: Werbung blockiert die Sendung nie
 */
(function () {
  "use strict";
  var BREAK_EVERY = 1800, BREAK_MIN = 120, BREAK_MAX = 300, TAIL = 60, STARTUP_MS = 12000, LOAD_MS = 4000;
  var root = document.querySelector(".player[data-werbung]");
  var content = root && root.querySelector("iframe, video");
  if (!content || !window.fetch) return;

  var pool = [], used = {}, busy = false, last = 0, duration = 0, done = {};
  var loaded = Promise.race([
    fetch(root.getAttribute("data-werbung")).then(function (r) { return r.ok ? r.json() : { spots: [] }; })
      .then(function (d) { pool = d.spots || []; }).catch(function () {}),
    new Promise(function (resolve) { setTimeout(resolve, LOAD_MS); })
  ]);

  // ── Auswahl: gewichtet zufällig, zuerst noch nicht gezeigte Spots ──
  function pick(list) {
    var total = list.reduce(function (n, s) { return n + s.weight; }, 0), draw = Math.random() * total;
    for (var i = 0; i < list.length; i++) { draw -= list[i].weight; if (draw < 0) return list[i]; }
    return list[list.length - 1];
  }
  function plan(min, max) {
    var chosen = [], total = 0;
    while (total < min) {
      var fitting = pool.filter(function (s) { return chosen.indexOf(s) < 0 && total + s.seconds <= max; });
      var fresh = fitting.filter(function (s) { return !used[s.id]; });
      if (!fitting.length) break;
      var spot = pick(fresh.length ? fresh : fitting);
      used[spot.id] = true;
      chosen.push(spot);
      total += spot.seconds;
    }
    return chosen;
  }

  // ── Anzeige ──
  var layer = document.createElement("div");
  layer.className = "ad-layer";
  layer.hidden = true;
  root.appendChild(layer);

  function clock(s) { s = Math.max(0, Math.ceil(s)); return Math.floor(s / 60) + ":" + ("0" + (s % 60)).slice(-2); }

  function playSpots(spots, finished) {
    if (!spots.length) { finished(); return; }
    busy = true;
    // Im Vollbild des Inhalts wäre der Spot nicht zu sehen.
    if (document.fullscreenElement === content) document.exitFullscreen().catch(function () {});
    layer.innerHTML = "";
    layer.hidden = false;
    var video = document.createElement("video"), label = document.createElement("div"), ai = document.createElement("div");
    video.playsInline = true;
    label.className = "ad-label";
    ai.className = "ad-ai";
    ai.textContent = "KI-generiert";
    layer.appendChild(video); layer.appendChild(label); layer.appendChild(ai);
    var index = -1, timer = null;

    function next() {
      clearTimeout(timer);
      index += 1;
      if (index >= spots.length) {
        video.onended = video.onerror = null;
        video.removeAttribute("src");
        layer.hidden = true;
        layer.innerHTML = "";
        busy = false;
        finished();
        return;
      }
      var spot = spots[index], at = index;
      ai.hidden = !spot.ai;
      label.textContent = "Werbung";
      timer = setTimeout(function () { if (index === at) next(); }, STARTUP_MS);
      video.src = spot.src;
      video.play().catch(function (e) {
        if (index !== at || e.name !== "NotAllowedError") return;
        video.muted = true; // Browser erlaubt keinen Ton ohne Klick
        video.play().catch(function () { if (index === at) next(); });
      });
    }
    video.onplaying = function () { clearTimeout(timer); };
    video.ontimeupdate = function () {
      var rest = (video.duration || spots[index].seconds) - video.currentTime;
      for (var i = index + 1; i < spots.length; i++) rest += spots[i].seconds;
      label.textContent = "Werbung · noch " + clock(rest);
    };
    video.onended = next;
    video.onerror = next;
    next();
  }

  // ── Inhalt steuern: <video> direkt, YouTube über dessen Nachrichten-Schnittstelle ──
  var isVideo = content.tagName === "VIDEO";
  function youtube(func) {
    if (content.contentWindow) content.contentWindow.postMessage(JSON.stringify({ event: "command", func: func, args: "" }), "*");
  }
  function pause() { if (isVideo) content.pause(); else youtube("pauseVideo"); }
  function resume() { if (isVideo) content.play().catch(function () {}); else youtube("playVideo"); }

  function onTime(now) {
    if (busy) return;
    var due = null;
    for (var at = BREAK_EVERY; at < duration - TAIL; at += BREAK_EVERY) if (at > last && at <= now && !done[at]) due = at;
    last = now;
    if (due === null) return;
    done[due] = true;
    var spots = plan(BREAK_MIN, BREAK_MAX);
    if (spots.length) { pause(); playSpots(spots, resume); }
  }

  function startContent() {
    if (isVideo) {
      content.ontimeupdate = function () { duration = content.duration || 0; onTime(content.currentTime); };
      resume();
      return;
    }
    // Neuer Frame statt neuer Adresse: so entsteht kein zusätzlicher Verlaufseintrag.
    var url = new URL(content.src), frame = content.cloneNode(false);
    if (/(^|\.)youtube(-nocookie)?\.com$/.test(url.hostname)) {
      url.searchParams.set("autoplay", "1");
      url.searchParams.set("enablejsapi", "1");
      url.searchParams.set("origin", location.origin);
      window.addEventListener("message", function (e) {
        if (e.source !== content.contentWindow || e.origin !== url.origin) return;
        var info;
        try { info = JSON.parse(e.data).info; } catch (err) { return; }
        if (!info) return;
        if (info.duration) duration = info.duration;
        if (typeof info.currentTime === "number") onTime(info.currentTime);
      });
      frame.addEventListener("load", function () {
        frame.contentWindow.postMessage(JSON.stringify({ event: "listening", id: "rsl", channel: "widget" }), "*");
      });
    }
    frame.src = url.href;
    content.replaceWith(frame);
    content = frame;
  }

  function start() {
    button.remove();
    loaded.then(function () { playSpots(plan(1, BREAK_MAX), startContent); });
  }

  // Start per Klick: so läuft der Spot mit Ton. In der TV-App startet die Wiedergabe von selbst.
  var button = document.createElement("button");
  button.type = "button";
  button.className = "ad-start";
  button.setAttribute("aria-label", "Abspielen");
  button.innerHTML = '<i class="bi bi-play-fill" aria-hidden="true"></i>';
  var poster = root.getAttribute("data-poster");
  if (poster) button.style.backgroundImage = 'url("' + encodeURI(poster).replace(/"/g, "%22") + '")';
  button.addEventListener("click", start, { once: true });
  root.appendChild(button);
  var tv = false;
  try { tv = new URLSearchParams(location.search).get("tv") === "1" || sessionStorage.getItem("rslTv") === "1"; } catch (e) { /* egal */ }
  if (tv) start();
})();
