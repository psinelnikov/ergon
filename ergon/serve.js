// Live dispatch state for the board: polls /live.json and redraws the LIVE table and the counts.
// On /review and /e/E-NNN it runs the quiz instead. Every value from the server goes in through textContent,
// never as HTML.
(function () {
  "use strict";

  // The quiz on /review and /e/E-NNN: one try per question, then the explanation. The score stays in the page.
  function quiz(box) {
    var total = +box.getAttribute("data-total") || 0, answered = 0, right = 0;
    var score = document.getElementById("quiz-score");
    [].slice.call(box.querySelectorAll(".q")).forEach(function (q) {
      var answer = +q.getAttribute("data-answer");
      var opts = [].slice.call(q.querySelectorAll("button.opt"));
      opts.forEach(function (b) {
        b.addEventListener("click", function () {
          if (q.classList.contains("done")) return;
          q.classList.add("done");
          var ok = +b.getAttribute("data-i") === answer;
          opts.forEach(function (o) {
            o.disabled = true;
            if (+o.getAttribute("data-i") === answer) o.classList.add("right");
          });
          if (!ok) b.classList.add("wrong");
          answered += 1;
          if (ok) right += 1;
          var v = q.querySelector(".verdict");
          if (v) v.textContent = ok ? "Right." : "Not quite.";
          var ex = q.querySelector(".explain");
          if (ex) ex.hidden = false;
          if (score) score.textContent = right + " right of " + answered + " answered (" + total + " in all)";
        });
      });
    });
  }

  var box = document.getElementById("quiz");
  if (box) quiz(box);
  if (!document.getElementById("live-body")) return;  // the rest is the board's

  var POLL_MS = 4000;
  var skew = 0;  // server clock minus ours, seconds
  var rows = [];

  function el(tag, text, cls) {
    var e = document.createElement(tag);
    if (text !== undefined && text !== null) e.textContent = String(text);
    if (cls) e.className = cls;
    return e;
  }

  function dur(s) {
    if (s === null || s === undefined || s < 0) return "—";
    s = Math.floor(s);
    var h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
    if (h) return h + "h " + (m < 10 ? "0" : "") + m + "m";
    if (m) return m + "m " + (sec < 10 ? "0" : "") + sec + "s";
    return sec + "s";
  }

  // A share of the limits arrives as text that limits.text() built (T-821): shown as it is.
  function use(x) { return typeof x === "string" && x ? x : "not measured"; }

  function draw() {
    var body = document.getElementById("live-body");
    var empty = document.getElementById("live-empty");
    var table = document.getElementById("live-table");
    if (!body) return;
    while (body.firstChild) body.removeChild(body.firstChild);
    var now = Date.now() / 1000 + skew;
    rows.forEach(function (r) {
      var tr = document.createElement("tr");
      var id = el("td", null, "id");
      var a = el("a", r.id);
      if (/^T-\d+$/.test(r.id)) a.setAttribute("href", "/t/" + r.id);
      id.appendChild(a);
      tr.appendChild(id);
      tr.appendChild(el("td", r.tier));
      tr.appendChild(el("td", r.since_ts ? dur(now - r.since_ts) : "—", "num"));
      tr.appendChild(el("td", r.round > 1 ? r.round : "1", "num"));
      tr.appendChild(el("td", use(r.spent), "num"));
      tr.appendChild(el("td", r.tokens === null || r.tokens === undefined ? "—" : Number(r.tokens).toLocaleString(), "num hide-narrow"));
      tr.appendChild(el("td", r.last || "—", "hide-narrow"));
      tr.appendChild(el("td", r.title, "why"));
      body.appendChild(tr);
    });
    if (table) table.hidden = rows.length === 0;
    if (empty) empty.hidden = rows.length !== 0;
  }

  // The Dispatch section (T-331): state line, use, start command and use by kind.
  function drawDispatch(v) {
    function set(id, text) {
      var e = document.getElementById(id);
      if (e) { e.textContent = text || ""; return e; }
    }
    set("dispatch-line", v.line);
    var sp = set("dispatch-spend", v.spend_line);
    if (sp) sp.hidden = !v.spend_line;
    set("dispatch-cmd", v.start);
    var st = document.getElementById("dispatch-start");
    if (st) st.hidden = !v.start;
    set("dispatch-period", v.period);
    var body = document.getElementById("dispatch-kinds");
    if (!body || !v.kinds) return;
    var auto = Array.isArray(v.auto_kinds) ? v.auto_kinds : [];
    while (body.firstChild) body.removeChild(body.firstChild);
    Object.keys(v.kinds).forEach(function (k) {
      var tr = document.createElement("tr");
      tr.appendChild(el("td", k));
      tr.appendChild(el("td", auto.indexOf(k) >= 0 ? "automatic" : "worker"));
      tr.appendChild(el("td", use(v.kinds[k]), "num"));
      body.appendChild(tr);
    });
  }

  function poll() {
    var x = new XMLHttpRequest();
    x.open("GET", "/live.json" + location.search);  // T-730: keep the board's ?label= filter
    x.timeout = 10000;
    x.onload = function () {
      if (x.status !== 200) return;
      var d;
      try { d = JSON.parse(x.responseText); } catch (e) { return; }
      skew = (d.now_ts || Date.now() / 1000) - Date.now() / 1000;
      rows = Array.isArray(d.doing) ? d.doing : [];
      Object.keys(d.counts || {}).forEach(function (k) {
        var c = document.getElementById("count-" + k);
        if (c) c.textContent = String(d.counts[k]);
      });
      if (d.dispatch) drawDispatch(d.dispatch);
      var st = document.getElementById("live-at");
      if (st) st.textContent = "updated " + new Date().toLocaleTimeString();
      draw();
    };
    x.send();
  }

  poll();
  setInterval(poll, POLL_MS);
  setInterval(draw, 1000);
})();
