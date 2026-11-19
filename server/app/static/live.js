// Live updates: the server pushes ready-made HTML fragments over one WebSocket (see app/live.py); this script swaps
// them into the regions marked data-live="<topic>" [data-q="<filter>"]. Without JavaScript the page is simply a
// normal server-rendered page. If the socket cannot be kept open, the same fragments are polled every 15 s.
(function () {
  "use strict";
  var regions = Array.prototype.slice.call(document.querySelectorAll("[data-live]"));
  var indicator = document.getElementById("live-indicator");
  var reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  var pending = {};       // topic|q -> html waiting for a visible tab or a free focus
  var ws = null, retry = 0, failures = 0, everOpen = false, pollTimer = null, mode = "off";

  function key(el) { return el.getAttribute("data-live") + "|" + (el.getAttribute("data-q") || ""); }

  function wants() {
    var seen = {}, out = [];
    regions.forEach(function (el) {
      var k = key(el);
      if (!seen[k]) { seen[k] = 1; out.push({ t: el.getAttribute("data-live"), q: el.getAttribute("data-q") || "" }); }
    });
    return out;
  }

  function show(state) {
    mode = state;
    if (!indicator) return;
    indicator.hidden = false;
    indicator.className = "live " + (state === "on" || state === "poll" ? "on" : "off");
    indicator.lastElementChild.textContent = state === "on" ? "Live" : state === "poll" ? "Live (every 15 s)" : "Disconnected, reconnecting …";
  }

  function beat() {
    if (!indicator || reduced) return;
    indicator.classList.remove("beat");
    void indicator.offsetWidth;
    indicator.classList.add("beat");
  }

  function openKeys(el) {
    var keys = {};
    el.querySelectorAll("details[open][data-k]").forEach(function (d) { keys[d.getAttribute("data-k")] = 1; });
    return keys;
  }

  function swap(el, html) {
    var keys = openKeys(el);
    var before = {};
    el.querySelectorAll(".li").forEach(function (r) { before[r.textContent] = 1; });
    var hadRows = Object.keys(before).length > 0;
    el.innerHTML = html;
    el.querySelectorAll("details[data-k]").forEach(function (d) { if (keys[d.getAttribute("data-k")]) d.open = true; });
    if (hadRows && !reduced) {
      el.querySelectorAll(".li").forEach(function (r) { if (!before[r.textContent]) r.classList.add("flash"); });
    }
    if (window.pnInitCharts) window.pnInitCharts(el);
    tick();
  }

  function apply(topic, q, html) {
    regions.forEach(function (el) {
      if (el.getAttribute("data-live") !== topic || (el.getAttribute("data-q") || "") !== q) return;
      var k = topic + "|" + q;
      var active = document.activeElement;
      if (document.hidden || (active && active !== document.body && el.contains(active) && /^(A|BUTTON|INPUT|SELECT|SUMMARY)$/.test(active.tagName))) {
        pending[k] = html;     // do not move things under the user's finger; applied later
        return;
      }
      delete pending[k];
      swap(el, html);
    });
  }

  function flush() {
    Object.keys(pending).forEach(function (k) {
      var i = k.indexOf("|");
      apply(k.slice(0, i), k.slice(i + 1), pending[k]);
    });
  }

  // "3 s ago" ticking without a push
  function ago(s) {
    s = Math.max(0, Math.floor(s));
    if (s < 90) return s + " s ago";
    if (s < 5400) return Math.round(s / 60) + " min ago";
    if (s < 129600) return Math.round(s / 3600) + " h ago";
    return Math.round(s / 86400) + " days ago";
  }
  function tick() {
    var now = Date.now() / 1000;
    document.querySelectorAll("time[data-ago]").forEach(function (t) {
      t.textContent = ago(now - Number(t.getAttribute("data-ago")));
    });
  }
  setInterval(tick, 1000);

  // Chart metric switch: swap the figures in place instead of reloading the page.
  document.addEventListener("click", function (ev) {
    var a = ev.target.closest && ev.target.closest("a[data-metric]");
    var region = a && a.closest("[data-live=kpi]");
    if (!region || ev.metaKey || ev.ctrlKey || ev.shiftKey) return;
    ev.preventDefault();
    var q = "metric=" + encodeURIComponent(a.getAttribute("data-metric"));
    region.setAttribute("data-q", q);
    fetch("/fragments/kpi?q=" + encodeURIComponent(q), { credentials: "same-origin" })
      .then(function (r) { return r.ok ? r.text() : null; })
      .then(function (html) { if (html) { swap(region, html); history.replaceState(null, "", "/dashboard?" + q); subscribe(); } })
      .catch(function () { location.href = a.href; });
  });

  // --- WebSocket
  function connect() {
    var url = (location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws";
    try { ws = new WebSocket(url); } catch (e) { return lost(); }
    ws.onopen = function () {
      everOpen = true; retry = 0; failures = 0;
      stopPolling();
      show("on");
      subscribe();
    };
    ws.onmessage = function (ev) {
      var data;
      try { data = JSON.parse(ev.data); } catch (e) { return; }
      if (data.topic) { apply(data.topic, data.q || "", data.html); beat(); }
    };
    ws.onclose = function (ev) {
      ws = null;
      if (ev && ev.code === 1008) { failures += 3; }     // refused (session ended or proxy): let the polling decide
      lost();
    };
    ws.onerror = function () { /* onclose follows */ };
  }

  function subscribe() {
    if (ws && ws.readyState === 1) ws.send(JSON.stringify({ subscribe: wants() }));
  }

  function lost() {
    failures += 1;
    show(mode === "poll" ? "poll" : "off");
    if (failures >= 3) startPolling();
    var delay = Math.min(30000, 1000 * Math.pow(2, retry++)) * (0.7 + Math.random() * 0.6);
    setTimeout(connect, delay);
  }

  // --- polling fallback
  function pollOnce() {
    wants().forEach(function (w) {
      fetch("/fragments/" + encodeURIComponent(w.t) + "?q=" + encodeURIComponent(w.q), { credentials: "same-origin", headers: { "Accept": "text/html" } })
        .then(function (r) {
          if (r.status === 401 || r.redirected) { location.href = "/login"; return null; }
          return r.ok ? r.text() : null;
        })
        .then(function (html) { if (html !== null && html !== undefined) apply(w.t, w.q, html); })
        .catch(function () {});
    });
  }
  function startPolling() {
    if (pollTimer) return;
    show("poll");
    pollOnce();
    pollTimer = setInterval(pollOnce, 15000);
  }
  function stopPolling() { if (pollTimer) { clearInterval(pollTimer); pollTimer = null; } }

  document.addEventListener("visibilitychange", function () {
    if (document.hidden) return;
    flush();
    subscribe();                  // a fresh snapshot after the tab was hidden
    if (pollTimer) pollOnce();
  });
  document.addEventListener("focusout", function () { setTimeout(flush, 50); });

  tick();
  if (regions.length && "WebSocket" in window) { show("off"); connect(); }
  else if (regions.length) { startPolling(); }
})();
