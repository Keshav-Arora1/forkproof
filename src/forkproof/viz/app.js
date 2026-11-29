(function () {


  var STATUS = {
    SAFE: { color: "#3fb98a", text: "Safe", note: "every gate passed and nothing crossed an opaque boundary" },
    WARN: { color: "#cdb85a", text: "Warn", note: "allowed, with findings to review" },
    INCOMPLETE: { color: "#5fb0cc", text: "Incomplete", note: "cannot be proven safe; see missing evidence" },
    BLOCK: { color: "#e5534b", text: "Blocked", note: "a gate proved a violation; canonical store unchanged" }
  };
  var GATES = { G1_REALITY: "data reality", G2_CFG: "control flow", G3_RACE: "concurrency", G4_SKILL: "skill drift", G0_OPAQUE: "observability" };
  var KINDS = { sql: "SQL query", code: "Code change", workflow: "Workflow change", migration: "Schema migration", skill: "Skill edit", composite: "Change set" };
  var LAYER_CENTER = { A: [-0.55, -0.42], B: [-0.62, 0.45], C: [0.48, -0.30], D: [0.50, 0.52], E: [0.0, -0.75], P: [0.0, 0.08] };
  var REDUCED = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  function el(tag, attrs, children) {
    var n = document.createElement(tag);
    if (attrs) for (var k in attrs) {
      if (k === "text") n.textContent = attrs[k];
      else if (k === "html") n.innerHTML = attrs[k];
      else n.setAttribute(k, attrs[k]);
    }
    (children || []).forEach(function (c) { if (c) n.appendChild(c); });
    return n;
  }

  function glyph(status) {
    var c = (STATUS[status] || STATUS.WARN).color;
    var p;
    if (status === "SAFE") p = '<circle cx="9" cy="9" r="7" fill="none" stroke="' + c + '" stroke-width="2"/><path d="M5.6 9.2l2.3 2.3 4.5-4.7" fill="none" stroke="' + c + '" stroke-width="2" stroke-linecap="round"/>';
    else if (status === "BLOCK") p = '<path d="M9 1.5l7.5 7.5L9 16.5 1.5 9z" fill="' + c + '"/><path d="M6.4 6.4l5.2 5.2M11.6 6.4l-5.2 5.2" stroke="#0f1418" stroke-width="2" stroke-linecap="round"/>';
    else if (status === "INCOMPLETE") p = '<circle cx="9" cy="9" r="7" fill="none" stroke="' + c + '" stroke-width="2" stroke-dasharray="3.2 2.4"/><circle cx="9" cy="9" r="2.2" fill="' + c + '"/>';
    else p = '<path d="M9 2l7.5 13h-15z" fill="none" stroke="' + c + '" stroke-width="2" stroke-linejoin="round"/><path d="M9 7v3.6" stroke="' + c + '" stroke-width="2" stroke-linecap="round"/><circle cx="9" cy="13" r="1.1" fill="' + c + '"/>';
    var s = el("span", { "class": "fp-glyph", "aria-hidden": "true", html: '<svg viewBox="0 0 18 18" width="18" height="18">' + p + "</svg>" });
    return s;
  }

  function hash(str) {
    var h = 2166136261;
    for (var i = 0; i < str.length; i++) { h ^= str.charCodeAt(i); h = Math.imul(h, 16777619); }
    return (h >>> 0) / 4294967295;
  }

  function layout(nodes, rels) {
    var idx = {};
    nodes.forEach(function (n, i) {
      idx[n.id] = i;
      var c = LAYER_CENTER[n.layer] || [0, 0];
      n.x = c[0] + (hash(n.id) - 0.5) * 0.5;
      n.y = c[1] + (hash(n.id + "y") - 0.5) * 0.5;
      n.vx = 0; n.vy = 0;
    });
    var links = rels.map(function (r) { return [idx[r.s], idx[r.d]]; }).filter(function (l) { return l[0] !== undefined && l[1] !== undefined; });
    var n = nodes.length;
    var iters = Math.max(40, Math.min(300, Math.floor(60000 / Math.max(1, n))));
    var k = 0.9 / Math.sqrt(Math.max(1, n));
    for (var it = 0; it < iters; it++) {
      var alpha = 1 - it / iters;
      for (var i = 0; i < n; i++) {
        var a = nodes[i];
        for (var j = i + 1; j < n; j++) {
          var b = nodes[j];
          var dx = a.x - b.x, dy = a.y - b.y;
          var d2 = dx * dx + dy * dy + 1e-4;
          var f = (k * k) / d2 * 0.02;
          a.vx += dx * f; a.vy += dy * f; b.vx -= dx * f; b.vy -= dy * f;
        }
      }
      links.forEach(function (l) {
        var a = nodes[l[0]], b = nodes[l[1]];
        var dx = b.x - a.x, dy = b.y - a.y;
        var d = Math.sqrt(dx * dx + dy * dy) + 1e-6;
        var f = (d - k * 1.4) * 0.06;
        a.vx += dx / d * f; a.vy += dy / d * f; b.vx -= dx / d * f; b.vy -= dy / d * f;
      });
      nodes.forEach(function (p) {
        var c = LAYER_CENTER[p.layer] || [0, 0];
        p.vx += (c[0] - p.x) * 0.012; p.vy += (c[1] - p.y) * 0.012;
        p.x += p.vx * alpha; p.y += p.vy * alpha;
        p.vx *= 0.55; p.vy *= 0.55;
      });
    }
    var minx = Infinity, maxx = -Infinity, miny = Infinity, maxy = -Infinity;
    nodes.forEach(function (p) { minx = Math.min(minx, p.x); maxx = Math.max(maxx, p.x); miny = Math.min(miny, p.y); maxy = Math.max(maxy, p.y); });
    var sx = maxx - minx || 1, sy = maxy - miny || 1;
    nodes.forEach(function (p) { p.nx = (p.x - minx) / sx; p.ny = (p.y - miny) / sy; });
    return idx;
  }

  function tween(obj, key, to, ms, done, alive) {
    if (alive && !alive()) return;
    if (REDUCED || ms <= 0) { obj[key] = to; if (done) done(); return; }
    var from = obj[key], t0 = performance.now();
    function step(now) {
      if (alive && !alive()) return;
      var t = Math.min(1, (now - t0) / ms);
      var e = 1 - Math.pow(1 - t, 3);
      obj[key] = from + (to - from) * e;
      if (t < 1) requestAnimationFrame(step); else if (done) done();
    }
    requestAnimationFrame(step);
  }

  function Stage(host, graph, opts) {
    this.host = host; this.opts = opts || {};
    this.canvas = el("canvas", { role: "img", "aria-label": "Graph of the workspace with the witness subgraph highlighted" });
    this.tip = el("div", { "class": "fp-tip", role: "tooltip" });
    host.appendChild(this.canvas); host.appendChild(this.tip);
    this.graph = graph;
    this.idx = layout(graph.nodes, graph.rels);
    this.state = { split: 0, dim: 0, pulse: 0 };
    this.witness = null;
    this.extras = {};
    var self = this;
    this.resize = function () { self.fit(); self.draw(); };
    if (window.ResizeObserver) new ResizeObserver(this.resize).observe(host); else window.addEventListener("resize", this.resize);
    this.canvas.addEventListener("mousemove", function (e) { self.hover(e); });
    this.canvas.addEventListener("mouseleave", function () { self.tip.style.opacity = 0; });
    this.fit();
  }
  Stage.prototype.fit = function () {
    var r = this.host.getBoundingClientRect();
    var dpr = Math.min(2, window.devicePixelRatio || 1);
    this.w = Math.max(200, r.width); this.h = Math.max(160, r.height);
    this.canvas.width = this.w * dpr; this.canvas.height = this.h * dpr;
    this.ctx = this.canvas.getContext("2d");
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  };
  Stage.prototype.panes = function () {
    var s = this.state.split, w = this.w, h = this.h, pad = 30;
    if (this.opts.single || (w < 560 && s > 0.5)) return [{ x: pad, y: pad + 6, w: w - pad * 2 - (w < 560 ? 90 : 0), h: h - pad * 2 - 6, fork: s > 0.5 || this.opts.single, alpha: 1 }];
    var leftW = w * (1 - 0.5 * s);
    var panes = [{ x: pad, y: pad + 6, w: leftW - pad * 2, h: h - pad * 2 - 6, fork: false, alpha: 1 - 0.35 * s }];
    if (s > 0.01) panes.push({ x: leftW + pad * 0.5, y: pad + 6, w: w - leftW - pad * 1.5, h: h - pad * 2 - 6, fork: true, alpha: s });
    return panes;
  };
  Stage.prototype.pos = function (n, p) {
    var x = p.x + n.nx * p.w, y = p.y + n.ny * p.h;
    var W = this.witness;
    if (W && p.fork && W.focus[n.id]) {
      var f = W.focus[n.id], k = this.state.dim;
      x += (p.x + f[0] * p.w - x) * k; y += (p.y + f[1] * p.h - y) * k;
    }
    return [x, y];
  };
  Stage.prototype.shape = function (ctx, n, x, y, r) {
    ctx.beginPath();
    if (n.layer === "B") ctx.rect(x - r, y - r, r * 2, r * 2);
    else if (n.layer === "C") { ctx.moveTo(x, y - r * 1.25); ctx.lineTo(x + r * 1.25, y); ctx.lineTo(x, y + r * 1.25); ctx.lineTo(x - r * 1.25, y); ctx.closePath(); }
    else if (n.layer === "D") { ctx.moveTo(x, y - r * 1.3); ctx.lineTo(x + r * 1.2, y + r); ctx.lineTo(x - r * 1.2, y + r); ctx.closePath(); }
    else ctx.arc(x, y, r, 0, Math.PI * 2);
  };
  Stage.prototype.draw = function () {
    var ctx = this.ctx, self = this, nodes = this.graph.nodes, rels = this.graph.rels;
    ctx.clearRect(0, 0, this.w, this.h);
    var W = this.witness, st = this.state;
    this.panes().forEach(function (p) {
      ctx.save();
      ctx.globalAlpha = p.alpha;
      if (!self.opts.single && p.fork) {
        ctx.strokeStyle = "rgba(227,154,45,0.35)"; ctx.setLineDash([4, 5]); ctx.lineWidth = 1;
        ctx.strokeRect(p.x - 12, p.y - 14, p.w + 24, p.h + 24); ctx.setLineDash([]);
      }
      var dim = p.fork ? st.dim : 0;
      ctx.lineWidth = 0.6;
      rels.forEach(function (r) {
        var a = nodes[self.idx[r.s]], b = nodes[self.idx[r.d]];
        if (!a || !b) return;
        if (!p.fork && (self.extras[a.id] || self.extras[b.id])) return;
        if (W && p.fork && W.relKey[r.s + "|" + r.d + "|" + r.t]) return;
        var pa = self.pos(a, p), pb = self.pos(b, p);
        ctx.strokeStyle = "rgba(122,138,150," + (0.22 * (1 - dim * 0.8)) + ")";
        ctx.beginPath(); ctx.moveTo(pa[0], pa[1]); ctx.lineTo(pb[0], pb[1]); ctx.stroke();
      });
      if (W && p.fork) {
        var lit = st.pulse;
        W.order.forEach(function (r, i) {
          var a = nodes[self.idx[r[0]]], b = nodes[self.idx[r[1]]];
          if (!a || !b) return;
          var pa = self.pos(a, p), pb = self.pos(b, p);
          var frac = Math.max(0, Math.min(1, lit - i));
          ctx.strokeStyle = "rgba(227,154,45," + (0.25 + 0.65 * frac) + ")";
          ctx.lineWidth = 1 + 1.2 * frac;
          ctx.beginPath(); ctx.moveTo(pa[0], pa[1]); ctx.lineTo(pa[0] + (pb[0] - pa[0]) * frac, pa[1] + (pb[1] - pa[1]) * frac); ctx.stroke();
          if (frac > 0 && frac < 1) {
            ctx.fillStyle = "#f3c27a"; ctx.beginPath();
            ctx.arc(pa[0] + (pb[0] - pa[0]) * frac, pa[1] + (pb[1] - pa[1]) * frac, 3.2, 0, Math.PI * 2); ctx.fill();
          }
        });
      }
      nodes.forEach(function (n) {
        if (!p.fork && self.extras[n.id]) return;
        var q = self.pos(n, p);
        var inW = W && p.fork && W.nodeSet[n.id];
        ctx.globalAlpha = p.alpha * (inW ? 1 : (1 - dim * 0.75));
        ctx.fillStyle = inW ? "#e39a2d" : (self.extras[n.id] ? "#8fa3b0" : "#4d5b66");
        self.shape(ctx, n, q[0], q[1], inW ? 4.6 : 2.6);
        ctx.fill();
      });
      ctx.globalAlpha = p.alpha;
      if (W && p.fork && st.dim > 0.5) {
        ctx.font = "500 11.5px " + getComputedStyle(self.host).getPropertyValue("--sans");
        W.nodes.forEach(function (id) {
          var n = nodes[self.idx[id]]; if (!n) return;
          var q = self.pos(n, p);
          var txt = n.title.length > 34 ? n.title.slice(0, 33) + "\u2026" : n.title;
          var tw = ctx.measureText(txt).width;
          var x = q[0] + 9, y = q[1] + 4;
          var maxX = p.x + p.w + 10;
          if (x + tw > maxX) { txt = txt.slice(0, Math.max(6, Math.floor(txt.length * (maxX - x) / tw) - 1)) + "\u2026"; tw = ctx.measureText(txt).width; }
          ctx.fillStyle = "rgba(15,20,24,0.82)"; ctx.fillRect(x - 3, y - 11, tw + 6, 15);
          ctx.fillStyle = "#e8ecee"; ctx.fillText(txt, x, y);
        });
      }
      ctx.restore();
    });
  };
  Stage.prototype.hover = function (e) {
    var r = this.canvas.getBoundingClientRect(), mx = e.clientX - r.left, my = e.clientY - r.top;
    var best = null, bd = 144, self = this;
    this.panes().forEach(function (p) {
      self.graph.nodes.forEach(function (n) {
        if (!p.fork && self.extras[n.id]) return;
        var q = self.pos(n, p), d = (q[0] - mx) * (q[0] - mx) + (q[1] - my) * (q[1] - my);
        if (d < bd) { bd = d; best = [n, q]; }
      });
    });
    if (!best) { this.tip.style.opacity = 0; return; }
    this.tip.innerHTML = "";
    this.tip.appendChild(el("div", { text: best[0].title }));
    this.tip.appendChild(el("code", { text: best[0].label + "  " + best[0].id.slice(0, 60) }));
    this.tip.style.left = Math.min(this.w - 240, best[1][0] + 12) + "px";
    this.tip.style.top = Math.max(4, best[1][1] - 46) + "px";
    this.tip.style.opacity = 1;
  };
  Stage.prototype.show = function (v, onDone) {
    var self = this, gen = this.gen = (this.gen || 0) + 1;
    var alive = function () { return self.gen === gen; };
    if (!v || !v.witness) { this.witness = null; tween(this.state, "dim", 0, 160, null, alive); tween(this.state, "split", this.opts.single ? 0 : 1, 280, null, alive); this.animate(320, onDone); return; }
    var relKey = {}, nodeSet = {};
    v.witness.rels.forEach(function (r) { relKey[r[0] + "|" + r[1] + "|" + r[2]] = true; });
    v.witness.nodes.forEach(function (id) { nodeSet[id] = true; });
    var cols = ["P", "A", "B", "C", "D", "E"], byCol = {}, focus = {}, self2 = this;
    v.witness.nodes.forEach(function (id) {
      var n = self2.graph.nodes[self2.idx[id]]; if (!n) return;
      (byCol[n.layer] = byCol[n.layer] || []).push(n);
    });
    var columns = [];
    cols.forEach(function (c) {
      if (!byCol[c]) return;
      var list = byCol[c].sort(function (a, b) { return a.title < b.title ? -1 : 1; });
      var nsub = Math.ceil(list.length / 9), per = Math.ceil(list.length / nsub);
      for (var k = 0; k < nsub; k++) columns.push(list.slice(k * per, (k + 1) * per));
    });
    columns.forEach(function (list, ci) {
      list.forEach(function (n, ri) {
        focus[n.id] = [0.04 + (columns.length === 1 ? 0.3 : ci * (0.58 / Math.max(1, columns.length - 1))),
                       (ri + 1) / (list.length + 1)];
      });
    });
    this.witness = { relKey: relKey, nodeSet: nodeSet, nodes: v.witness.nodes, order: v.witness.rels, focus: focus };
    this.state.pulse = 0; this.state.dim = 0;
    if (!this.opts.single) this.state.split = Math.min(this.state.split, 0.0);
    tween(this.state, "split", this.opts.single ? 0 : 1, 280, function () {
      tween(self.state, "dim", 1, 200, function () {
        tween(self.state, "pulse", v.witness.rels.length, Math.min(2400, 240 * v.witness.rels.length + 1), onDone, alive);
      }, alive);
    }, alive);
    this.animate(280 + 200 + Math.min(2400, 240 * v.witness.rels.length) + 120);
  };
  Stage.prototype.animate = function (ms, done) {
    var self = this, t0 = performance.now();
    function frame(now) { self.draw(); if (now - t0 < ms && !REDUCED) requestAnimationFrame(frame); else { self.draw(); if (done) done(); } }
    requestAnimationFrame(frame);
  };

  function bars(t) {
    var max = Math.max(t.raw, t.frontier, 1);
    var wrap = el("div", { "class": "fp-bars", role: "group", "aria-label": "Context size" });
    [["Full workspace", t.raw, ""], ["Causal frontier", t.frontier, " front"]].forEach(function (row) {
      var b = el("div", { "class": "fp-bar" + row[2] });
      b.appendChild(el("span", { text: row[0] }));
      var track = el("span"); var fill = el("i"); fill.style.width = (100 * row[1] / max).toFixed(1) + "%"; track.appendChild(fill);
      b.appendChild(track); b.appendChild(el("b", { text: row[1].toLocaleString("en-US") }));
      wrap.appendChild(b);
    });
    return wrap;
  }

  function diffPre(text) {
    var pre = el("pre");
    text.split("\n").forEach(function (line) {
      var s = el("span", { text: line + "\n" });
      if (line[0] === "+" && line.slice(0, 3) !== "+++") s.className = "add";
      if (line[0] === "-" && line.slice(0, 3) !== "---") s.className = "del";
      pre.appendChild(s);
    });
    return pre;
  }

  function detail(v) {
    var st = STATUS[v.status] || STATUS.WARN;
    var box = el("div", { "class": "fp-detail" });
    var head = el("div", { "class": "fp-head" }, [glyph(v.status), el("h2", { text: v.title })]);
    box.appendChild(head);
    var line = el("p", { "class": "fp-note" });
    line.innerHTML = '<span class="fp-status" style="color:' + st.color + '">' + st.text + "</span>: " + st.note + ". " + (KINDS[v.kind] || v.kind) +
      ", verified in a :memory: fork of " + (v.fork.nodes || 0).toLocaleString("en-US") + " nodes.";
    box.appendChild(line);
    if (v.findings.length) {
      var ul = el("ul", { "class": "fp-findings", "aria-label": "Findings" });
      v.findings.forEach(function (f) {
        var li = el("li");
        li.appendChild(glyph(f.severity));
        var h = el("div"); h.appendChild(el("span", { "class": "code", text: f.code.toLowerCase().replace(/_/g, " ") }));
        h.appendChild(el("span", { "class": "gate", text: GATES[f.gate] || f.gate }));
        li.appendChild(h); li.appendChild(el("p", { text: f.message }));
        ul.appendChild(li);
      });
      box.appendChild(ul);
    }
    v.impact.forEach(function (t) {
      var p = el("p", { "class": "fp-impact" });
      var m = t.match(/\(([\d.]+)x\)/);
      p.textContent = "Measured on the data: " + t.replace(/ \([\d.]+x\)/, "") + (m ? ". " : "");
      if (m) { var b = el("b", { text: m[1] + "x" }); p.appendChild(b); p.appendChild(document.createTextNode(" the canonical value.")); }
      box.appendChild(p);
    });
    var metrics = el("div", { "class": "fp-metrics" });
    var tok = el("div"); tok.appendChild(el("h3", { text: "Context an agent needs to fix it", style: "font-size:14px;margin-bottom:8px" }));
    tok.appendChild(bars(v.tokens));
    tok.appendChild(el("p", { "class": "fp-note", text: "Tokens counted with " + v.tokens.tokenizer + "." }));
    metrics.appendChild(tok);
    var tm = el("dl", { "class": "fp-timing" });
    [["Fork", v.timings.fork], ["Apply", v.timings.apply], ["Gates", v.timings.gates], ["Witness", v.timings.witness], ["Total", v.timings.total]].forEach(function (r) {
      tm.appendChild(el("dt", { text: r[0] })); tm.appendChild(el("dd", { text: (r[1] || 0).toFixed(1) + " ms" }));
    });
    var tmw = el("div"); tmw.appendChild(el("h3", { text: "Measured on this run", style: "font-size:14px;margin-bottom:8px" })); tmw.appendChild(tm);
    metrics.appendChild(tmw);
    box.appendChild(metrics);
    if (v.sql) { var d0 = el("details"); d0.appendChild(el("summary", { text: "Proposed SQL" })); d0.appendChild(el("pre", { text: v.sql })); box.appendChild(d0); }
    if (v.witness) {
      var d = el("details", v.status === "BLOCK" ? { open: "" } : null);
      var plural = function (n, w) { return n + " " + w + (n === 1 ? "" : "s"); };
      d.appendChild(el("summary", { text: "Witness in .gram (" + plural(v.witness.nodes.length, "node") + ", " + plural(v.witness.rels.length, "edge") + ", minimized from " + v.witness.from + (v.witness.lossless ? ", re-verified" : "") + ")" }));
      d.appendChild(el("pre", { text: v.witness.gram }));
      box.appendChild(d);
    }
    v.repairs.forEach(function (r) {
      var d = el("details"); d.appendChild(el("summary", { text: "Skill repair for " + r.skill + ": " + r.status.toLowerCase().replace(/_/g, " ") }));
      d.appendChild(diffPre(r.diff || "no change")); box.appendChild(d);
    });
    return box;
  }

  function stamp(node, v) {
    var st = STATUS[v.status] || STATUS.WARN;
    node.innerHTML = "";
    node.appendChild(glyph(v.status));
    var t = el("span", { text: st.text }); t.style.color = st.color; node.appendChild(t);
    node.appendChild(el("small", { text: v.findings.length + (v.findings.length === 1 ? " finding" : " findings") }));
  }

  window.FORKPROOF_MOUNT = function (rid) {
    var root = document.getElementById(rid);
    var data = JSON.parse(document.getElementById(rid + "-data").textContent);
    var mode = root.getAttribute("data-mode");
    if (mode === "card") {
      var v = data.verdicts[0];
      var main = el("div", { style: "padding:14px" });
      root.appendChild(main);
      if (v.witness_graph && v.witness_graph.nodes.length) {
        var stageHost = el("div", { "class": "fp-stage" });
        var s1 = el("div", { "class": "fp-stamp" }); stageHost.appendChild(s1);
        main.appendChild(stageHost);
        var stage = new Stage(stageHost, v.witness_graph, { single: true });
        stamp(s1, v); setTimeout(function () { s1.classList.add("on"); }, 40);
        stage.show(v);
      }
      main.appendChild(detail(v));
      return;
    }
    var nodes = data.graph.nodes.slice(), known = {};
    nodes.forEach(function (n) { known[n.id] = true; });
    var rels = data.graph.rels.slice(), extras = {};
    data.verdicts.forEach(function (v) {
      if (!v.witness_graph) return;
      v.witness_graph.nodes.forEach(function (n) { if (!known[n.id]) { known[n.id] = true; extras[n.id] = true; nodes.push(n); } });
      v.witness_graph.rels.forEach(function (r) { rels.push(r); });
    });
    var c = data.stats.counts, total = 0;
    for (var k in c) if (k[0] !== "_") total += c[k];
    var strip = el("dl", { "class": "fp-strip" });
    [["Canonical store", total.toLocaleString("en-US") + " nodes"], ["Relationships", (c._relationships || 0).toLocaleString("en-US")],
     ["Tables profiled", String(data.stats.tables.length)], ["Loaded in", Object.values(data.stats.load_ms).reduce(function (a, b) { return a + b; }, 0).toFixed(0) + " ms"],
     ["Ontology stored natively", data.stats.native_ontology ? "yes" : "no"]].forEach(function (r) {
      strip.appendChild(el("div", null, [el("dt", { text: r[0] }), el("dd", { text: r[1] })]));
    });
    root.appendChild(el("header", { "class": "fp-top" }, [el("h1", { "class": "fp-brand", html: "FORKPROOF <span>" + data.title.replace(/</g, "&lt;") + "</span>" }), strip]));
    var body = el("div", { "class": "fp-body" });
    var list = el("nav", { "class": "fp-list", role: "tablist", "aria-label": "Proposals", "aria-orientation": "vertical" });
    var mainEl = el("main", { "class": "fp-main" });
    var stageHost = el("section", { "class": "fp-stage", "aria-label": "Fork stage" });
    var panes = el("div", { "class": "fp-panes" }, [el("span", { text: "Canonical store (never written during verification)" }), el("span", { text: ":memory: fork with the proposal applied" })]);
    var stampEl = el("div", { "class": "fp-stamp", "aria-live": "polite" });
    stageHost.appendChild(panes); stageHost.appendChild(stampEl);
    var detailHost = el("div");
    mainEl.appendChild(stageHost); mainEl.appendChild(detailHost);
    body.appendChild(list); body.appendChild(mainEl); root.appendChild(body);
    var stage = new Stage(stageHost, { nodes: nodes, rels: rels }, {});
    stage.extras = extras;
    root.__fpStage = stage;
    stage.draw();
    var buttons = [], selectToken = 0;
    function select(i, focus) {
      var token = ++selectToken;
      buttons.forEach(function (b, j) { b.setAttribute("aria-selected", j === i ? "true" : "false"); b.tabIndex = j === i ? 0 : -1; });
      if (focus) buttons[i].focus();
      var v = data.verdicts[i];
      detailHost.innerHTML = ""; detailHost.appendChild(detail(v));
      if (window.FORKPROOF_EXTEND) window.FORKPROOF_EXTEND(detailHost.firstChild, i, v);
      stampEl.classList.remove("on"); panes.classList.add("split");
      stage.show(v, function () { if (token !== selectToken) return; stamp(stampEl, v); stampEl.classList.add("on"); });
      if (REDUCED) { stamp(stampEl, v); stampEl.classList.add("on"); }
    }
    data.verdicts.forEach(function (v, i) {
      var b = el("button", { "class": "fp-item", role: "tab", "aria-selected": "false" });
      b.appendChild(glyph(v.status));
      b.appendChild(el("span", { "class": "t", text: v.title }));
      b.appendChild(el("span", { "class": "k", text: (STATUS[v.status] || {}).text + ", " + (KINDS[v.kind] || v.kind).toLowerCase() }));
      b.addEventListener("click", function () { select(i, false); });
      b.addEventListener("keydown", function (e) {
        if (e.key === "ArrowDown" || e.key === "ArrowRight") { e.preventDefault(); select(Math.min(buttons.length - 1, i + 1), true); }
        if (e.key === "ArrowUp" || e.key === "ArrowLeft") { e.preventDefault(); select(Math.max(0, i - 1), true); }
      });
      buttons.push(b); list.appendChild(b);
    });
    root.__fpSelect = select;
    if (window.FORKPROOF_AFTER_MOUNT) window.FORKPROOF_AFTER_MOUNT(root);
    if (buttons.length) select(0, false);
    else detailHost.appendChild(el("p", { "class": "fp-empty", text: "No proposals verified yet. Run ws.verify(...) and pass the verdicts to report_html." }));
  };
})();
