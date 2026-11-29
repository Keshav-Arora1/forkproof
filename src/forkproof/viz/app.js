(function () {
  var STATUS = {
    SAFE: { color: "#52d690", word: "Safe.", text: "Safe", reason: "Every gate passed and nothing the change touches crossed an opaque boundary." },
    WARN: { color: "#e7c94a", word: "Warning.", text: "Warning", reason: "Allowed, with findings to review." },
    INCOMPLETE: { color: "#9cc8f0", word: "Incomplete.", text: "Incomplete", reason: "Cannot be proven safe." },
    BLOCK: { color: "#ff5a4a", word: "Blocked.", text: "Blocked", reason: "A gate proved a violation." }
  };
  var CODES = {
    FANOUT_INFLATION: "Join multiplies rows", FILTER_LEAKS_EXCLUDED_ROWS: "Excluded rows leak in", MISSING_REQUIRED_FILTER: "Required filter missing",
    UNIT_MISMATCH: "Wrong unit", DEPRECATED_METRIC: "Retired metric", SOFT_DELETE_LEAK: "Deleted rows counted",
    OUTER_JOIN_NULLIFIED: "Outer join turned inner", NULL_JOIN_KEY_DROP: "Null keys drop rows", METRIC_GRAIN_MISMATCH: "Metric read from the wrong table",
    AUTH_GUARD_DROPPED: "Auth guard bypassed", GUARD_WEAKENED: "Guard no longer on every path", UNGUARDED_MUTATION: "Unguarded write",
    ERROR_SWALLOWED: "Error swallowed", TAINTED_SINK: "SQL built from input", BOUNDARY_CHANGED: "Boundary moved",
    DOUBLE_EFFECT: "Effect runs twice", LOCK_INVERSION_DEADLOCK: "Deadlock", STATE_SPACE_BUDGET: "Search budget reached",
    SKILL_STALE: "Skill out of date", SKILL_BROKEN_REF: "Skill points at a missing name", UNPROFILED_TABLE: "Table without a data profile",
    SYNTAX_ERROR: "File does not parse", UNCAPTURED_TRIGGER: "Trigger body not captured"
  };
  var GATES = { G1_REALITY: "data reality", G2_CFG: "control flow", G3_RACE: "concurrency", G4_SKILL: "skill drift", G0_OPAQUE: "observability" };
  var KINDS = { sql: "SQL query", code: "Code change", workflow: "Workflow change", migration: "Schema migration", skill: "Skill edit", composite: "Change set" };
  var LANES = [["P", "Proposal"], ["A", "Ontology"], ["B", "Data"], ["C", "Code"], ["D", "Workflows"], ["E", "Skills"]];
  var REDUCED = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  var C = { track: "rgba(122,140,131,", node: "#6b7b74", amber: "#f2a93b", white: "#f4f1e8", red: "#ff5a4a", green: "#52d690", ink3: "#8f9c95" };

  function el(tag, attrs, kids) {
    var n = document.createElement(tag);
    if (attrs) for (var k in attrs) {
      if (attrs[k] === null || attrs[k] === undefined) continue;
      if (k === "text") n.textContent = attrs[k]; else if (k === "html") n.innerHTML = attrs[k]; else n.setAttribute(k, attrs[k]);
    }
    (kids || []).forEach(function (c) { if (c) n.appendChild(c); });
    return n;
  }
  function codeName(code) { return CODES[code] || (code.indexOf("OPAQUE_") === 0 ? "Code it cannot see through" : code.toLowerCase().replace(/_/g, " ")); }
  function plural(n, w) { return n + " " + w + (n === 1 ? "" : "s"); }
  function ms(x) { return (x || 0) < 10 ? (x || 0).toFixed(1) + " ms" : Math.round(x) + " ms"; }

  function signalSVG(status) {
    var lit = { BLOCK: 0, WARN: 1, INCOMPLETE: 1, SAFE: 2 }[status];
    var colors = ["#ff5a4a", status === "INCOMPLETE" ? "#9cc8f0" : "#e7c94a", "#52d690"];
    var lamps = colors.map(function (c, i) {
      var on = i === lit, cy = 26 + i * 44;
      return (on ? '<circle cx="27" cy="' + cy + '" r="19" fill="' + c + '" opacity="0.22"/>' : "") +
        '<circle cx="27" cy="' + cy + '" r="13" fill="' + (on ? c : "#232d29") + '" stroke="' + (on ? c : "#34413b") + '" stroke-width="1.5"/>' +
        (on ? '<circle cx="23" cy="' + (cy - 4) + '" r="3.5" fill="#fff" opacity="0.35"/>' : "");
    }).join("");
    return '<svg class="fp-signal" viewBox="0 0 54 140" role="img" aria-label="Signal showing ' + (STATUS[status] || {}).text + '">' +
      '<rect x="3" y="2" width="48" height="136" rx="24" fill="#0b100e" stroke="#2a3732"/>' + lamps + "</svg>";
  }

  // ---------------------------------------------------------------- board
  function curve(ctx, a, b, sameLane) {
    ctx.moveTo(a[0], a[1]);
    if (sameLane) {
      var mx = (a[0] + b[0]) / 2, lift = 14 + Math.min(40, Math.abs(b[0] - a[0]) * 0.12);
      ctx.quadraticCurveTo(mx, Math.min(a[1], b[1]) - lift, b[0], b[1]);
    } else {
      var my = (a[1] + b[1]) / 2;
      ctx.bezierCurveTo(a[0], my, b[0], my, b[0], b[1]);
    }
  }
  function curvePoint(a, b, sameLane, t) {
    if (sameLane) {
      var mx = (a[0] + b[0]) / 2, lift = 14 + Math.min(40, Math.abs(b[0] - a[0]) * 0.12), cy = Math.min(a[1], b[1]) - lift, u = 1 - t;
      return [u * u * a[0] + 2 * u * t * mx + t * t * b[0], u * u * a[1] + 2 * u * t * cy + t * t * b[1]];
    }
    var my = (a[1] + b[1]) / 2, v = 1 - t;
    return [v * v * v * a[0] + 3 * v * v * t * a[0] + 3 * v * t * t * b[0] + t * t * t * b[0],
            v * v * v * a[1] + 3 * v * v * t * my + 3 * v * t * t * my + t * t * t * b[1]];
  }

  function Board(host, graph, opts) {
    this.host = host; this.graph = graph; this.opts = opts || {};
    this.canvas = el("canvas", { role: "img", "aria-label": "Interlocking panel: the workspace graph by layer, with the proof route lit" });
    this.tip = el("div", { "class": "fp-tip", role: "tooltip" });
    host.appendChild(this.canvas); host.appendChild(this.tip);
    this.idx = {};
    var self = this;
    graph.nodes.forEach(function (n, i) { self.idx[n.id] = i; });
    this.adj = graph.nodes.map(function () { return []; });
    graph.rels.forEach(function (r) {
      var a = self.idx[r.s], b = self.idx[r.d];
      if (a !== undefined && b !== undefined) { self.adj[a].push(b); self.adj[b].push(a); }
    });
    this.extras = opts.extras || {};
    this.active = {};
    this.st = { fork: opts.single ? 1 : 0, extras: 1, iso: 0, route: 0, verdict: 0 };
    this.focus = {};
    this.w = null; this.gen = 0;
    var resize = function () { self.fit(); self.isolate(); self.draw(); };
    if (window.ResizeObserver) new ResizeObserver(resize).observe(host); else window.addEventListener("resize", resize);
    this.canvas.addEventListener("mousemove", function (e) { self.hover(e); });
    this.canvas.addEventListener("mouseleave", function () { self.tip.style.opacity = 0; });
    this.fit();
  }
  Board.prototype.fit = function () {
    var r = this.host.getBoundingClientRect(), dpr = Math.min(2, window.devicePixelRatio || 1);
    this.W = Math.max(260, r.width); this.H = Math.max(240, r.height);
    this.canvas.width = this.W * dpr; this.canvas.height = this.H * dpr;
    this.ctx = this.canvas.getContext("2d"); this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    this.layout();
  };
  Board.prototype.layout = function () {
    var self = this, nodes = this.graph.nodes, narrow = this.W < 620;
    var left = narrow ? 18 : 120, right = this.W - 22;
    var miniTop = 34, miniH = this.opts.single ? 0 : 74;
    var forkTop = this.opts.single ? 18 : miniTop + miniH + 40, forkBottom = this.H - 18;
    var present = {};
    nodes.forEach(function (n) { if (!self.extras[n.id] || self.active[n.id]) present[n.layer] = true; });
    var lanes = LANES.filter(function (l) { return present[l[0]]; });
    var laneH = (forkBottom - forkTop) / Math.max(1, lanes.length);
    var miniLaneH = miniH / Math.max(1, lanes.length);
    this.lanes = lanes.map(function (l, i) { return { key: l[0], name: l[1], top: forkTop + i * laneH, h: laneH, mtop: miniTop + i * miniLaneH, mh: miniLaneH }; });
    this.box = { left: left, right: right, miniTop: miniTop, miniH: miniH, forkTop: forkTop, forkBottom: forkBottom, narrow: narrow };
    var laneOf = {};
    this.lanes.forEach(function (l, i) { laneOf[l.key] = i; });
    var groups = this.lanes.map(function () { return []; });
    nodes.forEach(function (n, i) {
      if (laneOf[n.layer] === undefined) { n.x = n.mx = -50; n.y = n.my = -50; n.lane = 0; return; }
      groups[laneOf[n.layer]].push(i);
    });
    groups.forEach(function (g) { g.sort(function (a, b) { return nodes[a].id < nodes[b].id ? -1 : 1; }); });
    var pos = new Array(nodes.length);
    function place() { groups.forEach(function (g) { g.forEach(function (ni, k) { pos[ni] = (k + 0.5) / g.length; }); }); }
    place();
    for (var sweep = 0; sweep < 8; sweep++) {
      groups.forEach(function (g) {
        var bary = {};
        g.forEach(function (ni) {
          var nb = self.adj[ni], s = 0, c = 0;
          nb.forEach(function (m) { s += pos[m]; c += 1; });
          bary[ni] = c ? (s / c) * 0.7 + pos[ni] * 0.3 : pos[ni];
        });
        g.sort(function (a, b) { return bary[a] - bary[b]; });
      });
      place();
    }
    var width = right - left;
    groups.forEach(function (g, li) {
      var lane = self.lanes[li], perRow = Math.max(4, Math.floor(width / 15)), rows = Math.max(1, Math.ceil(g.length / perRow));
      var cols = Math.ceil(g.length / rows);
      g.forEach(function (ni, k) {
        var col = Math.floor(k / rows), row = k % rows, n = nodes[ni];
        n.x = left + (cols === 1 ? 0.5 : (col + 0.5) / cols) * width;
        n.y = lane.top + lane.h * (rows === 1 ? 0.56 : 0.3 + 0.52 * row / (rows - 1));
        n.mx = left + (cols === 1 ? 0.5 : (col + 0.5) / cols) * width;
        n.my = lane.mtop + lane.mh * 0.5;
        n.lane = li;
      });
    });
    // A proposed node sits just under the base node it replaces, so the
    // before and after of one function line up.
    nodes.forEach(function (n) {
      if (!self.extras[n.id]) return;
      var twin = nodes[self.idx[n.id.replace(/^[a-z]+\|/, "")]];
      if (!twin || twin === n) return;
      var lane = self.lanes[twin.lane];
      n.x = twin.x + 3; n.mx = twin.mx;
      n.y = twin.y + 11 > lane.top + lane.h - 6 ? twin.y - 11 : twin.y + 11;
      n.my = twin.my; n.lane = twin.lane;
    });
  };
  Board.prototype.p = function (n) {
    var f = this.st.fork, e = REDUCED ? 1 : 1 - Math.pow(1 - f, 3);
    var x = this.opts.single ? n.x : n.mx + (n.x - n.mx) * e, y = this.opts.single ? n.y : n.my + (n.y - n.my) * e;
    var fo = this.focus && this.focus[n.id];
    if (fo) { var k = this.st.iso; x += (fo[0] - x) * k; y += (fo[1] - y) * k; }
    return [x, y];
  };
  // Witness isolation: the proof's nodes slide out of the crowd and line up
  // in the order the route visits them, each staying on its own layer.
  Board.prototype.isolate = function () {
    var self = this, W = this.w;
    this.focus = {};
    this.splitLanes = {};
    if (!W) return;
    var ids = W.nodes.filter(function (id) { return self.idx[id] !== undefined; });
    ids.sort(function (a, b) { return (W.reachedAt[a] || 0) - (W.reachedAt[b] || 0); });
    var B = this.box, width = B.right - B.left, byRow = {};
    this.splitLanes = {};
    var isProp = function (id) { return /^[a-z]+\|/.test(id); };
    var laneHas = {};
    ids.forEach(function (id) {
      var ln = self.graph.nodes[self.idx[id]].lane;
      laneHas[ln] = laneHas[ln] || {};
      laneHas[ln][isProp(id) ? "p" : "b"] = true;
    });
    ids.forEach(function (id) {
      var ln = self.graph.nodes[self.idx[id]].lane, split = laneHas[ln].p && laneHas[ln].b;
      if (split) self.splitLanes[ln] = true;
      var key = ln + (split ? (isProp(id) ? ":after" : ":before") : "");
      (byRow[key] = byRow[key] || []).push(id);
    });
    Object.keys(byRow).forEach(function (key) {
      var row = byRow[key], ln = parseInt(key, 10), lane = self.lanes[ln], m = row.length;
      var off = key.indexOf(":before") > 0 ? -lane.h * 0.22 : key.indexOf(":after") > 0 ? lane.h * 0.22 : 0;
      row.forEach(function (id, i) {
        var zig = !off && m > 7 ? (i % 2 ? 1 : -1) * Math.min(22, lane.h * 0.2) : 0;
        self.focus[id] = [B.left + 34 + (m === 1 ? 0.5 : i / (m - 1)) * (width - 68), lane.top + lane.h * 0.5 + off + zig];
      });
    });
  };
  Board.prototype.draw = function () {
    var ctx = this.ctx, self = this, nodes = this.graph.nodes, rels = this.graph.rels, st = this.st, B = this.box, W = this.w;
    var sans = getComputedStyle(this.host).getPropertyValue("--sans") || "sans-serif";
    var display = getComputedStyle(this.host).getPropertyValue("--display") || "sans-serif";
    ctx.clearRect(0, 0, this.W, this.H);

    if (!this.opts.single) {
      ctx.fillStyle = "#121a17"; ctx.fillRect(0, 0, this.W, B.miniTop + B.miniH + 14);
      ctx.font = "500 12.5px " + sans; ctx.fillStyle = C.ink3; ctx.textBaseline = "alphabetic";
      ctx.fillText("Canonical store", B.narrow ? 18 : 22, 22);
      var lockText = "Locked: verification never writes here";
      ctx.fillText(lockText, this.W - 22 - ctx.measureText(lockText).width, 22);
      nodes.forEach(function (n) {
        if (self.extras[n.id]) return;
        ctx.fillStyle = "rgba(143,156,149,0.55)"; ctx.fillRect(n.mx - 1.5, n.my - 1.5, 3, 3);
      });
      ctx.strokeStyle = "#2a3732"; ctx.beginPath(); ctx.moveTo(0, B.miniTop + B.miniH + 14.5); ctx.lineTo(this.W, B.miniTop + B.miniH + 14.5); ctx.stroke();
      ctx.font = "500 12.5px " + sans; ctx.fillStyle = st.fork > 0.05 ? C.amber : C.ink3;
      ctx.globalAlpha = Math.min(1, st.fork * 1.5);
      ctx.fillText(":memory: fork with the proposal applied", B.narrow ? 18 : 22, B.forkTop - 14);
      ctx.globalAlpha = 1;
    }
    var fa = this.opts.single ? 1 : st.fork;
    ctx.globalAlpha = fa;
    this.lanes.forEach(function (l, i) {
      if (i % 2 === 0) { ctx.fillStyle = "rgba(255,255,255,0.018)"; ctx.fillRect(0, l.top, self.W, l.h); }
      if (!B.narrow) {
        ctx.font = "600 17px " + display; ctx.fillStyle = "#9aa69f"; ctx.textBaseline = "middle";
        ctx.fillText(l.name, 22, l.top + l.h * 0.56);
      }
    });
    ctx.textBaseline = "alphabetic";
    if (W && this.splitLanes && st.iso > 0.5) {
      ctx.globalAlpha = fa * Math.min(1, (st.iso - 0.5) * 2);
      ctx.font = "500 11.5px " + sans; ctx.fillStyle = C.ink3;
      Object.keys(this.splitLanes).forEach(function (ln) {
        var l = self.lanes[ln];
        ctx.textAlign = "right";
        ctx.fillText("before", B.left + 24, l.top + l.h * 0.28 + 4);
        ctx.fillText("after", B.left + 24, l.top + l.h * 0.72 + 4);
        ctx.textAlign = "left";
      });
      ctx.globalAlpha = fa;
    }
    var dimAll = W ? 0.7 * st.iso : 0;
    ctx.lineWidth = 0.7;
    rels.forEach(function (r) {
      var a = nodes[self.idx[r.s]], b = nodes[self.idx[r.d]];
      if (!a || !b) return;
      if ((self.extras[a.id] && !self.active[a.id]) || (self.extras[b.id] && !self.active[b.id])) return;
      if ((self.extras[a.id] || self.extras[b.id]) && st.extras < 0.5) return;
      if (W && W.relKey[r.s + "|" + r.d + "|" + r.t]) return;
      ctx.strokeStyle = C.track + (0.32 * (1 - Math.min(0.8, dimAll))) + ")";
      ctx.beginPath(); curve(ctx, self.p(a), self.p(b), a.lane === b.lane); ctx.stroke();
    });
    nodes.forEach(function (n) {
      var q = self.p(n), extra = self.extras[n.id];
      if (extra && !self.active[n.id]) return;
      if (extra) {
        if (st.extras <= 0) return;
        ctx.globalAlpha = fa * st.extras;
        ctx.fillStyle = C.white; ctx.fillRect(q[0] - 3, q[1] - 3, 6, 6);
        ctx.globalAlpha = fa;
      } else {
        ctx.fillStyle = C.node; ctx.globalAlpha = fa * (1 - Math.min(0.6, dimAll));
        ctx.fillRect(q[0] - 3.5, q[1] - 1.5, 7, 3);
        ctx.globalAlpha = fa;
      }
    });
    if (W) {
      W.order.forEach(function (r, i) {
        var a = nodes[self.idx[r[0]]], b = nodes[self.idx[r[1]]];
        if (!a || !b) return;
        var frac = Math.max(0, Math.min(1, st.route - i));
        if (frac <= 0) return;
        var pa = self.p(a), pb = self.p(b), same = a.lane === b.lane;
        ctx.save();
        ctx.shadowColor = C.amber; ctx.shadowBlur = 10; ctx.strokeStyle = C.amber; ctx.lineWidth = 2;
        ctx.beginPath(); ctx.moveTo(pa[0], pa[1]);
        var steps = 28;
        for (var k = 1; k <= Math.ceil(steps * frac); k++) { var pt = curvePoint(pa, pb, same, Math.min(frac, k / steps)); ctx.lineTo(pt[0], pt[1]); }
        ctx.stroke();
        if (frac < 1) {
          var head = curvePoint(pa, pb, same, frac);
          ctx.fillStyle = "#fff3d6"; ctx.beginPath(); ctx.arc(head[0], head[1], 3.4, 0, Math.PI * 2); ctx.fill();
        }
        ctx.restore();
      });
      var verdictColor = (STATUS[W.status] || STATUS.WARN).color;
      W.nodes.forEach(function (id) {
        var n = nodes[self.idx[id]]; if (!n) return;
        var reached = W.reachedAt[id] === undefined ? 0 : st.route - W.reachedAt[id];
        if (reached <= 0 && W.order.length) return;
        var q = self.p(n), bad = st.verdict > 0.5 && W.bad[id];
        ctx.save();
        ctx.shadowColor = bad ? verdictColor : C.amber; ctx.shadowBlur = bad ? 16 : 10;
        ctx.fillStyle = bad ? verdictColor : C.amber;
        ctx.beginPath(); ctx.arc(q[0], q[1], bad ? 5.5 : 4.5, 0, Math.PI * 2); ctx.fill();
        ctx.restore();
      });
      if (st.verdict > 0) {
        ctx.globalAlpha = fa * st.verdict;
        ctx.font = "500 12px " + sans;
        var placed = [];
        var PRI = { Function: 0, AuthGuard: 0, StateMutation: 0, Sink: 0, ErrorSink: 0, OpaqueRegion: 0, MetricDef: 0, JoinTelemetry: 0,
                    JoinRule: 1, Column: 1, ProposedQuery: 0, ExternalEffect: 0, WorkflowState: 1, ResourceLock: 0, AgentSkill: 0, MissingRef: 0,
                    UnitSignature: 1, ColumnProfile: 2, Table: 2, HttpRoute: 0, WorkflowActor: 2, WorkflowSpec: 2, BasicBlock: 3 };
        var labelled = W.nodes.slice().filter(function (id) { return nodes[self.idx[id]]; })
          .sort(function (a, b) { var na = nodes[self.idx[a]], nb = nodes[self.idx[b]]; return (PRI[na.label] === undefined ? 2 : PRI[na.label]) - (PRI[nb.label] === undefined ? 2 : PRI[nb.label]); })
          .slice(0, 14);
        labelled.forEach(function (id, k) {
          var n = nodes[self.idx[id]]; if (!n) return;
          var q = self.p(n), txt = n.title.length > 34 ? n.title.slice(0, 33) + "\u2026" : n.title;
          var tw = ctx.measureText(txt).width, x = Math.min(self.W - tw - 10, Math.max(8, q[0] - tw / 2));
          var fo = self.focus[id], ln = self.lanes[n.lane], mid = ln.top + ln.h * 0.5;
          var up = fo && Math.abs(fo[1] - mid) > 1 ? fo[1] < mid : (fo ? Object.keys(self.focus).indexOf(id) : k) % 2 === 0;
          var y = q[1] + (up ? -12 : 20);
          for (var t = 0; t < 8 && placed.some(function (b) { return Math.abs(b[1] - y) < 15 && x < b[0] + b[2] + 6 && b[0] < x + tw + 6; }); t++) y += (up ? -15 : 15);
          y = Math.max(14, Math.min(self.H - 8, y));
          placed.push([x, y, tw]);
          ctx.fillStyle = "rgba(10,15,13,0.86)"; ctx.fillRect(x - 4, y - 11, tw + 8, 16);
          ctx.fillStyle = W.bad[id] ? "#ffd9d4" : "#f4f1e8"; ctx.fillText(txt, x, y + 1);
        });
      }
      ctx.globalAlpha = 1;
    } else if (st.verdict > 0) {
      nodes.forEach(function (n) {
        if (!self.extras[n.id] || !self.active[n.id]) return;
        var q = self.p(n);
        ctx.save(); ctx.globalAlpha = st.verdict; ctx.shadowColor = C.green; ctx.shadowBlur = 12; ctx.fillStyle = C.green;
        ctx.beginPath(); ctx.arc(q[0], q[1], 4, 0, Math.PI * 2); ctx.fill(); ctx.restore();
      });
      if (this.safeGlow) {
        var msg = "Every gate ran on this fork. No route reaches a violation.";
        ctx.font = "600 18px " + display; ctx.globalAlpha = st.verdict;
        var tw = ctx.measureText(msg).width, x = (this.W - tw) / 2, y = (B.forkTop + B.forkBottom) / 2;
        ctx.fillStyle = "rgba(10,15,13,0.86)"; ctx.fillRect(x - 16, y - 22, tw + 32, 36);
        ctx.strokeStyle = C.green; ctx.lineWidth = 1; ctx.strokeRect(x - 16.5, y - 22.5, tw + 33, 37);
        ctx.fillStyle = C.green; ctx.fillText(msg, x, y + 2);
      }
    }
    ctx.globalAlpha = 1;
  };
  Board.prototype.hover = function (e) {
    var r = this.canvas.getBoundingClientRect(), mx = e.clientX - r.left, my = e.clientY - r.top, best = null, bd = 160, self = this;
    this.graph.nodes.forEach(function (n) {
      if (self.extras[n.id] && (self.st.extras < 0.5 || !self.active[n.id])) return;
      var q = self.p(n), d = (q[0] - mx) * (q[0] - mx) + (q[1] - my) * (q[1] - my);
      if (d < bd) { bd = d; best = [n, q]; }
    });
    if (!best) { this.tip.style.opacity = 0; return; }
    this.tip.innerHTML = "";
    this.tip.appendChild(el("div", { text: best[0].title }));
    this.tip.appendChild(el("code", { text: best[0].label + "  " + best[0].id.slice(0, 64) }));
    this.tip.style.left = Math.min(this.W - 260, best[1][0] + 12) + "px";
    this.tip.style.top = Math.max(4, best[1][1] - 50) + "px";
    this.tip.style.opacity = 1;
  };
  function tween(obj, key, to, dur, done, alive) {
    if (alive && !alive()) return;
    if (REDUCED || dur <= 0) { obj[key] = to; if (done) done(); return; }
    var from = obj[key], t0 = performance.now();
    function step(now) {
      if (alive && !alive()) return;
      var t = Math.min(1, (now - t0) / dur);
      obj[key] = from + (to - from) * (t < 1 ? 1 - Math.pow(1 - t, 3) : 1);
      if (t < 1) requestAnimationFrame(step); else if (done) done();
    }
    requestAnimationFrame(step);
  }
  Board.prototype.routeOrder = function (v) {
    var rels = v.witness.rels.slice(), extras = this.extras, adj = {};
    rels.forEach(function (r, i) { (adj[r[0]] = adj[r[0]] || []).push(i); (adj[r[1]] = adj[r[1]] || []).push(i); });
    var start = null;
    v.witness.nodes.forEach(function (id) { if (start === null && (id.indexOf("proposal:") === 0 || extras[id])) start = id; });
    if (start === null && rels.length) start = rels[0][0];
    var order = [], used = {}, seen = {}, queue = start ? [start] : [], reached = {};
    if (start) { seen[start] = true; reached[start] = 0; }
    while (queue.length || order.length < rels.length) {
      if (!queue.length) {
        var nxt = rels.findIndex(function (r, i) { return !used[i]; });
        if (nxt < 0) break;
        queue.push(rels[nxt][0]); seen[rels[nxt][0]] = true;
        if (reached[rels[nxt][0]] === undefined) reached[rels[nxt][0]] = order.length;
      }
      var u = queue.shift();
      (adj[u] || []).forEach(function (i) {
        if (used[i]) return;
        used[i] = true;
        var r = rels[i], other = r[0] === u ? r[1] : r[0];
        order.push(r);
        if (reached[other] === undefined) reached[other] = order.length - 1 + 0.9;
        if (!seen[other]) { seen[other] = true; queue.push(other); }
      });
    }
    v.witness.nodes.forEach(function (id) { if (reached[id] === undefined) reached[id] = 0; });
    return { order: order, reached: reached };
  };
  Board.prototype.show = function (v, done) {
    var self = this, gen = ++this.gen, alive = function () { return self.gen === gen; };
    this.active = {};
    (v.witness_graph ? v.witness_graph.nodes : []).forEach(function (n) { if (self.extras[n.id]) self.active[n.id] = true; });
    this.safeGlow = !v.witness && v.status === "SAFE";
    if (v.witness) {
      var relKey = {}, bad = {}, ro = this.routeOrder(v);
      v.witness.rels.forEach(function (r) { relKey[r[0] + "|" + r[1] + "|" + r[2]] = true; });
      v.findings.forEach(function (f) { if (f.severity === v.status) (f.witness || []).forEach(function (id) { bad[id] = true; }); });
      this.w = { relKey: relKey, nodes: v.witness.nodes, order: ro.order, reachedAt: ro.reached, bad: bad, status: v.status };
    } else this.w = null;
    this.layout();
    this.isolate();
    var st = this.st;
    st.route = 0; st.verdict = 0; st.iso = 0;
    if (!this.opts.single) { st.fork = 0; st.extras = 0; }
    var routeMs = this.w ? Math.min(2600, 200 * Math.max(1, this.w.order.length)) : 0;
    var isoMs = this.w ? 420 : 0;
    var total = (this.opts.single ? 0 : 420 + 220) + isoMs + routeMs + 260;
    if (!this.w) total += 300;
    var phaseRoute = function () {
      tween(st, "iso", 1, isoMs, function () {
        tween(st, "route", self.w ? self.w.order.length : 0, routeMs, function () {
          tween(st, "verdict", 1, 260, function () { self.draw(); if (done) done(); }, alive);
        }, alive);
      }, alive);
    };
    if (this.opts.single) phaseRoute();
    else tween(st, "fork", 1, 420, function () { tween(st, "extras", 1, 220, phaseRoute, alive); }, alive);
    var t0 = performance.now();
    var frame = function (now) {
      if (!alive()) return;
      self.draw();
      if (!REDUCED && now - t0 < total + 120) requestAnimationFrame(frame);
    };
    requestAnimationFrame(frame);
    if (REDUCED) { st.fork = 1; st.extras = 1; st.iso = 1; st.route = this.w ? this.w.order.length : 0; st.verdict = 1; this.draw(); if (done) done(); }
  };

  // ---------------------------------------------------------------- panels
  function hero(v, compact) {
    var s = STATUS[v.status] || STATUS.WARN;
    var top = v.findings.find(function (f) { return f.severity === v.status; });
    var reason = top ? codeName(top.code) + ": " + top.message : s.reason;
    var wrap = el("section", { "class": "fp-hero", "aria-live": "polite" });
    var sig = el("div", { html: signalSVG(v.status) });
    var mid = el("div");
    var word = el("h2", { "class": "fp-verdict-word", text: s.word });
    word.style.color = s.color;
    if (compact) word.style.fontSize = "64px";
    mid.appendChild(word);
    mid.appendChild(el("p", { "class": "fp-verdict-title", text: v.title }));
    mid.appendChild(el("p", { "class": "fp-verdict-reason", text: reason }));
    var fig = el("div", { "class": "fp-figure" });
    var imp = (v.impact || [])[0];
    if (imp && imp.ratio !== null && imp.ratio !== undefined && Math.abs(imp.ratio - 1) > 0.005) {
      fig.appendChild(el("b", { text: (imp.ratio >= 10 ? Math.round(imp.ratio) : imp.ratio.toFixed(2)) + "x" }));
      fig.appendChild(el("span", { text: "the canonical " + (imp.metric || "metric") + ", measured by running both on the data" }));
    } else if (v.witness) {
      fig.appendChild(el("b", { text: String(v.witness.rels.length) }));
      fig.appendChild(el("span", { text: plural(v.witness.rels.length, "edge").replace(/^\d+ /, "") + " in the minimal proof, " + (v.witness.lossless ? "re-verified in a clean fork" : "taken from the fork") }));
    } else {
      fig.appendChild(el("b", { text: ms(v.timings.total) }));
      fig.appendChild(el("span", { text: "to fork the store, run every gate, and dispose of the fork" }));
    }
    fig.querySelector("b").style.color = s.color;
    wrap.appendChild(sig); wrap.appendChild(mid); wrap.appendChild(fig);
    return wrap;
  }

  function lampEl(status) { var l = el("span", { "class": "lamp", "aria-hidden": "true" }); var c = (STATUS[status] || STATUS.WARN).color; l.style.background = c; l.style.boxShadow = "0 0 8px " + c; return l; }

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

  function evidence(v) {
    var box = el("section", { "class": "fp-evidence", "aria-label": "Evidence" });
    var why = el("div");
    why.appendChild(el("h3", { "class": "fp-h", text: v.findings.length ? "What the gates found" : "What the gates checked" }));
    if (v.findings.length) {
      var ul = el("ul", { "class": "fp-log" });
      v.findings.forEach(function (f) {
        var li = el("li");
        li.appendChild(lampEl(f.severity));
        var h = el("div");
        h.appendChild(el("span", { "class": "what", text: codeName(f.code) }));
        h.appendChild(el("span", { "class": "gate", text: GATES[f.gate] || f.gate }));
        li.appendChild(h);
        li.appendChild(el("p", { text: f.message }));
        ul.appendChild(li);
      });
      why.appendChild(ul);
    } else {
      why.appendChild(el("p", { "class": "fp-clear", text: "Data reality, control flow, concurrency, skill drift, and observability all ran against the fork and returned nothing. " + STATUS.SAFE.reason }));
    }
    (v.impact || []).forEach(function (i) { why.appendChild(el("p", { "class": "fp-clear", style: "margin-top:14px", text: "Measured on the data: " + i.text + "." })); });
    box.appendChild(why);

    var meas = el("div", { "class": "fp-measure" });
    var t = v.timings, parts = [["fork", "Fork", "#6f7f78"], ["apply", "Apply", "#9cc8f0"], ["gates", "Gates", "#f2a93b"], ["witness", "Witness", "#f4f1e8"]];
    var sum = parts.reduce(function (a, p) { return a + (t[p[0]] || 0); }, 0) || 1;
    var tl = el("div");
    tl.appendChild(el("h3", { "class": "fp-h", text: "This run, " + ms(t.total) }));
    var bar = el("div", { "class": "fp-timeline", role: "img", "aria-label": parts.map(function (p) { return p[1] + " " + ms(t[p[0]]); }).join(", ") });
    parts.forEach(function (p) { var i = el("i"); i.style.width = (100 * (t[p[0]] || 0) / sum) + "%"; i.style.background = p[2]; bar.appendChild(i); });
    tl.appendChild(bar);
    var key = el("div", { "class": "fp-tl-key" });
    parts.forEach(function (p) { var s = el("span"); var e = el("em"); e.style.background = p[2]; s.appendChild(e); s.appendChild(document.createTextNode(p[1] + " ")); s.appendChild(el("b", { text: ms(t[p[0]]) })); key.appendChild(s); });
    tl.appendChild(key);
    tl.appendChild(el("p", { "class": "fp-note", style: "margin-top:8px", text: (KINDS[v.kind] || v.kind) + " verified in a :memory: fork of " + (v.fork.nodes || 0).toLocaleString("en-US") + " nodes. The canonical store was not written." }));
    meas.appendChild(tl);
    var tok = el("div");
    tok.appendChild(el("h3", { "class": "fp-h", text: "Context to fix it" }));
    var max = Math.max(v.tokens.raw, v.tokens.frontier, 1), bars = el("div", { "class": "fp-bars" });
    [["Whole workspace", v.tokens.raw, ""], ["Proof only", v.tokens.frontier, " front"]].forEach(function (row) {
      var b = el("div", { "class": "fp-bar" + row[2] });
      b.appendChild(el("span", { text: row[0] }));
      var track = el("span"), fill = el("i"); fill.style.width = (100 * row[1] / max).toFixed(1) + "%"; track.appendChild(fill);
      b.appendChild(track); b.appendChild(el("b", { text: row[1].toLocaleString("en-US") }));
      bars.appendChild(b);
    });
    tok.appendChild(bars);
    tok.appendChild(el("p", { "class": "fp-note", style: "margin-top:8px", text: "Tokens, counted with " + v.tokens.tokenizer + ". The proof text is what an agent gets back." }));
    meas.appendChild(tok);
    box.appendChild(meas);

    var proof = el("div", { "class": "fp-proof" });
    if (v.sql) { var d0 = el("details"); d0.appendChild(el("summary", { text: "Proposed SQL" })); d0.appendChild(el("pre", { text: v.sql })); proof.appendChild(d0); }
    if (v.witness) {
      var d = el("details", v.status === "BLOCK" ? { open: "" } : null);
      d.appendChild(el("summary", { text: "Proof in .gram: " + plural(v.witness.nodes.length, "node") + ", " + plural(v.witness.rels.length, "edge") + ", minimized from " + v.witness.from + (v.witness.lossless ? ", re-verified" : "") }));
      d.appendChild(el("pre", { text: v.witness.gram }));
      proof.appendChild(d);
    }
    (v.repairs || []).forEach(function (r) {
      var dr = el("details"); dr.appendChild(el("summary", { text: "Skill repair for " + r.skill + ": " + r.status.toLowerCase().replace(/_/g, " ") }));
      dr.appendChild(diffPre(r.diff || "no change")); proof.appendChild(dr);
    });
    if (proof.childNodes.length) box.appendChild(proof);
    return box;
  }

  function legend() {
    var lg = el("div", { "class": "fp-legend", "aria-hidden": "true" });
    [["", "graph edge"], ["lit", "proof route"], ["new", "added by the proposal"], ["bad", "where it fails"]].forEach(function (x) {
      lg.appendChild(el("span", {}, [el("i", { "class": x[0] }), document.createTextNode(x[1])]));
    });
    return lg;
  }

  window.FORKPROOF_MOUNT = function (rid) {
    var root = document.getElementById(rid);
    var data = JSON.parse(document.getElementById(rid + "-data").textContent);
    var mode = root.getAttribute("data-mode");
    if (mode === "card") {
      var v = data.verdicts[0];
      root.appendChild(hero(v, true));
      if (v.witness_graph && v.witness_graph.nodes.length) {
        var bh = el("div", { "class": "fp-board" });
        var laneCount = {};
        v.witness_graph.nodes.forEach(function (n) { laneCount[n.layer] = 1; });
        bh.style.height = Math.min(460, 70 + Object.keys(laneCount).length * 120) + "px";
        root.appendChild(bh);
        root.appendChild(legend());
        var b1 = new Board(bh, v.witness_graph, { single: true });
        b1.show(v);
      }
      root.appendChild(evidence(v));
      return;
    }
    var nodes = data.graph.nodes.slice(), known = {}, rels = data.graph.rels.slice(), extras = {};
    nodes.forEach(function (n) { known[n.id] = true; });
    data.verdicts.forEach(function (v) {
      if (!v.witness_graph) return;
      v.witness_graph.nodes.forEach(function (n) { if (!known[n.id]) { known[n.id] = true; extras[n.id] = true; nodes.push(n); } });
      v.witness_graph.rels.forEach(function (r) { rels.push(r); });
    });
    var c = data.stats.counts, total = 0;
    for (var k in c) if (k[0] !== "_") total += c[k];
    var meter = el("dl", { "class": "fp-meter" });
    [["Graph", total.toLocaleString("en-US") + " nodes"], ["Edges", (c._relationships || 0).toLocaleString("en-US")],
     ["Tables profiled", String(data.stats.tables.length)],
     ["Loaded in", Math.round(Object.values(data.stats.load_ms).reduce(function (a, b) { return a + b; }, 0)) + " ms"],
     ["Ontology in Relate", data.stats.native_ontology ? "yes" : "no"]].forEach(function (r) {
      meter.appendChild(el("div", null, [el("dt", { text: r[0] }), el("dd", { text: r[1] })]));
    });
    root.appendChild(el("header", { "class": "fp-mast" }, [el("span", { "class": "fp-brand", text: "FORKPROOF" }), el("span", { "class": "fp-ws", text: data.title }), meter]));
    var heroHost = el("div");
    root.appendChild(heroHost);
    var tickets = el("nav", { "class": "fp-tickets", role: "tablist", "aria-label": "Proposals", "aria-orientation": "vertical" });
    var boardHost = el("div", { "class": "fp-board" });
    var stageCol = el("div", { "class": "fp-stagecol" }, [boardHost, legend()]);
    root.appendChild(el("div", { "class": "fp-bench" }, [tickets, stageCol]));
    var evHost = el("div");
    root.appendChild(evHost);
    var board = new Board(boardHost, { nodes: nodes, rels: rels }, { extras: extras });
    root.__fpStage = board;
    var buttons = [], token = 0;
    function select(i, focus) {
      var my = ++token, v = data.verdicts[i];
      buttons.forEach(function (b, j) { b.setAttribute("aria-selected", j === i ? "true" : "false"); b.tabIndex = j === i ? 0 : -1; });
      if (focus) buttons[i].focus();
      heroHost.innerHTML = ""; heroHost.appendChild(hero(v, false));
      evHost.innerHTML = ""; evHost.appendChild(evidence(v));
      if (window.FORKPROOF_EXTEND) window.FORKPROOF_EXTEND(evHost.firstChild, i, v);
      board.show(v, function () { if (my !== token) return; });
    }
    root.__fpSelect = select;
    data.verdicts.forEach(function (v, i) {
      var s = STATUS[v.status] || STATUS.WARN;
      var b = el("button", { "class": "fp-ticket", role: "tab", "aria-selected": "false", type: "button" });
      b.appendChild(lampEl(v.status));
      b.appendChild(el("span", { "class": "t", text: v.title }));
      b.appendChild(el("span", { "class": "k", text: s.text + ", " + (KINDS[v.kind] || v.kind).toLowerCase() }));
      b.addEventListener("click", function () { select(i, false); });
      b.addEventListener("keydown", function (e) {
        if (e.key === "ArrowRight" || e.key === "ArrowDown") { e.preventDefault(); select(Math.min(buttons.length - 1, i + 1), true); }
        if (e.key === "ArrowLeft" || e.key === "ArrowUp") { e.preventDefault(); select(Math.max(0, i - 1), true); }
      });
      buttons.push(b); tickets.appendChild(b);
    });
    if (window.FORKPROOF_AFTER_MOUNT) window.FORKPROOF_AFTER_MOUNT(root);
    if (buttons.length) select(0, false);
    else evHost.appendChild(el("p", { "class": "fp-clear", style: "padding:28px", text: "No proposals verified yet. Run ws.verify(...) and pass the verdicts to report_html." }));
  };
})();
