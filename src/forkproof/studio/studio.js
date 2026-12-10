// FORKPROOF studio: Relate compiled to WebAssembly, running in a dedicated worker.

function workerMain(BASE, YAML_URL) {
  let m = null, trap = null, yaml = null;
  let primary = null, storage = "memory", storageNote = "", canonicalSnap = null, schema = [];

  // JSON has one number type; Relate has INTEGER and FLOAT. Values listed
  // in a row's "f" are written with a decimal point so they stay FLOAT.
  function enc(v, isFloat) {
    if (typeof v === "number") return isFloat && Number.isInteger(v) ? v.toFixed(1) : JSON.stringify(v);
    if (Array.isArray(v)) return "[" + v.map(function (x) { return enc(x, isFloat); }).join(",") + "]";
    if (v && typeof v === "object") return "{" + Object.keys(v).map(function (k) { return JSON.stringify(k) + ":" + enc(v[k], false); }).join(",") + "}";
    return JSON.stringify(v);
  }
  function encProps(props, f) {
    const fl = {}; (f || []).forEach(function (k) { fl[k] = 1; });
    return "{" + Object.keys(props || {}).map(function (k) { return JSON.stringify(k) + ":" + enc(props[k], !!fl[k]); }).join(",") + "}";
  }
  function encNodes(rows) {
    return '{"rows":[' + rows.map(function (r) { return '{"labels":' + JSON.stringify(r.labels) + ',"props":' + encProps(r.props, r.f) + "}"; }).join(",") + "]}";
  }
  function encRels(rows) {
    return '{"rows":[' + rows.map(function (r) {
      return '{"s":' + JSON.stringify(r.s) + ',"t":' + JSON.stringify(r.t) + ',"d":' + JSON.stringify(r.d) + ',"p":' + encProps(r.p, r.f) + "}";
    }).join(",") + "]}";
  }
  function run(db, q, params) {
    const text = params === null || params === undefined ? null : (typeof params === "string" ? params : JSON.stringify(params));
    const env = JSON.parse(db.execute(q, text));
    if (env.error) throw new Error(env.error);
    return env.rows;
  }
  function chunks(xs, n) { const out = []; for (let i = 0; i < xs.length; i += n) out.push(xs.slice(i, i + n)); return out; }
  function applySchema(db) { schema.forEach(function (q) { run(db, q, null); }); }
  function hydrate(db, snap) {
    chunks(snap.nodes, 1000).forEach(function (rows) { run(db, "UNWIND $rows AS r CREATE (n:$(r.labels)) SET n = r.props", encNodes(rows)); });
    chunks(snap.rels, 1000).forEach(function (rows) {
      run(db, "UNWIND $rows AS r MATCH (a:FP {uid: r.s}), (b:FP {uid: r.d}) CREATE (a)-[x:$(r.t)]->(b) SET x = r.p", encRels(rows));
    });
  }
  function snapshotOf(db) {
    const nodes = run(db, "MATCH (n:FP) RETURN labels(n) AS labels, properties(n) AS props, " +
      "[k IN keys(n) WHERE n[k] IS :: FLOAT OR n[k] IS :: LIST<FLOAT>] AS f", null);
    const rels = run(db, "MATCH (a:FP)-[r]->(b:FP) RETURN a.uid AS s, type(r) AS t, properties(r) AS p, b.uid AS d, " +
      "[k IN keys(r) WHERE r[k] IS :: FLOAT OR r[k] IS :: LIST<FLOAT>] AS f", null);
    return { nodes: nodes, rels: rels };
  }
  function applyDelta(db, d) {
    d.remove_rels.forEach(function (r) {
      run(db, "MATCH (a:FP {uid: $s})-[x]->(b:FP {uid: $d}) WHERE type(x) = $t AND properties(x) = $p WITH x LIMIT 1 DELETE x",
        '{"s":' + JSON.stringify(r.s) + ',"t":' + JSON.stringify(r.t) + ',"d":' + JSON.stringify(r.d) + ',"p":' + encProps(r.p, r.f) + "}");
    });
    if (d.remove_nodes.length) run(db, "UNWIND $ids AS u MATCH (n:FP {uid: u}) DETACH DELETE n", { ids: d.remove_nodes });
    chunks(d.upsert_nodes, 1000).forEach(function (rows) {
      run(db, "UNWIND $rows AS r MERGE (n:FP {uid: r.props.uid}) SET n = r.props SET n:$(r.labels)", encNodes(rows));
    });
    chunks(d.add_rels, 1000).forEach(function (rows) {
      run(db, "UNWIND $rows AS r MATCH (a:FP {uid: r.s}), (b:FP {uid: r.d}) CREATE (a)-[x:$(r.t)]->(b) SET x = r.p", encRels(rows));
    });
  }
  function norm(v) {
    if (typeof v === "number") return Number.isInteger(v) ? v : Number(v.toPrecision(10));
    if (Array.isArray(v)) return v.map(norm);
    if (v && typeof v === "object") { const o = {}; Object.keys(v).sort().forEach(function (k) { o[k] = norm(v[k]); }); return o; }
    return v;
  }
  function sameRows(a, b) {
    const ka = a.map(function (r) { return JSON.stringify(norm(r)); }).sort();
    const kb = b.map(function (r) { return JSON.stringify(norm(r)); }).sort();
    if (ka.length !== kb.length) return false;
    for (let i = 0; i < ka.length; i++) if (ka[i] !== kb[i]) return false;
    return true;
  }
  function fork() {
    const db = new m.RelateDb();
    applySchema(db);
    hydrate(db, canonicalSnap);
    return db;
  }

  // ---- workflows: same graph shape and the same search as forkproof/explorer.py
  const OVERLAP = { ON_TIMEOUT: 1, EXPONENTIAL_BACKOFF: 1, ALWAYS_RETRY: 1, AT_LEAST_ONCE: 1 };
  function workflowRows(spec, rev) {
    const pre = rev === "base" ? "" : rev + "|", wf = spec.id, nodes = [], rels = [];
    const node = function (uid, labels, props) { props.uid = uid; nodes.push({ labels: ["FP"].concat(labels), props: props, f: [] }); return uid; };
    const w = node(pre + "wf:" + wf, ["WorkflowSpec"], { id: wf, rev: rev });
    Object.keys(spec.resources || {}).forEach(function (r) {
      const u = node(pre + "res:" + wf + ":" + r, ["WorkflowResource"], { name: r, workflow: wf, rev: rev, initial: JSON.stringify(spec.resources[r] || {}) });
      rels.push({ s: w, t: "HAS_RESOURCE", d: u, p: {} });
    });
    const locks = {};
    Object.keys(spec.actors || {}).forEach(function (an) {
      const a = spec.actors[an], retry = String(a.retry || "NONE").toUpperCase();
      const inst = parseInt(a.instances || (OVERLAP[retry] ? 2 : 1), 10);
      const au = node(pre + "actor:" + wf + ":" + an, ["WorkflowActor"], { name: an, workflow: wf, retry: retry, instances: inst, rev: rev });
      rels.push({ s: w, t: "HAS_ACTOR", d: au, p: {} });
      let prev = null;
      (a.steps || []).forEach(function (st, i) {
        const su = node(pre + "state:" + wf + ":" + an + ":" + i, ["WorkflowState"], {
          workflow: wf, actor: an, idx: i, op: st.op, rev: rev, resource: st.resource || "", field: st.field || "",
          value: String(st.value === undefined ? "" : st.value), skip_if: String(st.skip_if === undefined ? "" : st.skip_if),
          lock: st.lock || "", effect: st.name || "", state_name: an + "." + i + ":" + st.op + (st.name ? " " + st.name : "")
        });
        rels.push(prev === null ? { s: au, t: "FIRST_STATE", d: su, p: {} } : { s: prev, t: "NEXT_STATE", d: su, p: { retry_policy: retry } });
        prev = su;
        if ((st.op === "check" || st.op === "write") && st.resource)
          rels.push({ s: su, t: st.op === "check" ? "READS" : "WRITES", d: pre + "res:" + wf + ":" + st.resource, p: { field: st.field || "" } });
        if (st.op === "lock" || st.op === "unlock") {
          const lu = pre + "lock:" + wf + ":" + st.lock;
          if (!locks[lu]) { locks[lu] = 1; node(lu, ["ResourceLock"], { name: st.lock, workflow: wf, rev: rev }); }
          rels.push({ s: su, t: st.op === "lock" ? "ACQUIRES_LOCK" : "RELEASES_LOCK", d: lu, p: st.op === "lock" ? { order_rank: i } : {} });
        }
        if (st.op === "effect") {
          const eu = pre + "effect:" + wf + ":" + st.name;
          if (!nodes.some(function (n) { return n.props.uid === eu; })) node(eu, ["ExternalEffect"], { name: st.name, idempotent: !!st.idempotent, workflow: wf, rev: rev });
          rels.push({ s: su, t: "EMITS_EFFECT", d: eu, p: { idempotency_key: String(st.idempotency_key || "") } });
        }
      });
    });
    return { nodes: nodes, rels: rels };
  }
  function loadModel(db, wf, rev) {
    const w = run(db, "MATCH (w:WorkflowSpec {id: $id, rev: $rev}) RETURN w.uid AS uid", { id: wf, rev: rev });
    if (!w.length) return null;
    const resources = {};
    run(db, "MATCH (:WorkflowSpec {id: $id, rev: $rev})-[:HAS_RESOURCE]->(r:WorkflowResource) RETURN r.name AS name, r.initial AS initial, r.uid AS uid", { id: wf, rev: rev })
      .forEach(function (r) { resources[r.name] = { uid: r.uid, fields: r.initial && r.initial[0] === "{" ? JSON.parse(r.initial) : {} }; });
    const actors = run(db, "MATCH (:WorkflowSpec {id: $id, rev: $rev})-[:HAS_ACTOR]->(a:WorkflowActor) RETURN a.name AS name, a.instances AS instances, a.uid AS uid ORDER BY a.name", { id: wf, rev: rev })
      .map(function (a) {
        const steps = run(db, "MATCH (a:WorkflowActor {uid: $a})-[:FIRST_STATE]->(s0) MATCH (s0)-[:NEXT_STATE*0..64]->(s:WorkflowState) " +
          "OPTIONAL MATCH (s)-[ee:EMITS_EFFECT]->(e:ExternalEffect) OPTIONAL MATCH (s)-[:ACQUIRES_LOCK|RELEASES_LOCK]->(l:ResourceLock) " +
          "RETURN DISTINCT s.uid AS uid, s.idx AS idx, s.op AS op, s.resource AS resource, s.field AS field, s.value AS value, s.skip_if AS skip_if, " +
          "s.lock AS lock, s.effect AS effect, e.uid AS effect_uid, coalesce(e.idempotent, false) AS idempotent, coalesce(ee.idempotency_key, '') AS key, l.uid AS lock_uid ORDER BY idx", { a: a.uid });
        const seen = {}, ordered = [];
        steps.forEach(function (s) { if (!seen[s.uid]) { seen[s.uid] = 1; ordered.push(s); } });
        return { name: a.name, instances: Math.max(1, a.instances || 1), uid: a.uid, steps: ordered };
      });
    return { uid: w[0].uid, id: wf, resources: resources, actors: actors };
  }
  function explore(model, maxStates) {
    const inst = [];
    model.actors.forEach(function (a) { for (let k = 0; k < a.instances; k++) inst.push([a.name + "#" + (k + 1), a.steps]); });
    const fields = [];
    Object.keys(model.resources).sort().forEach(function (r) { Object.keys(model.resources[r].fields).sort().forEach(function (f) { fields.push([r, f]); }); });
    const fIdx = {}; fields.forEach(function (rf, i) { fIdx[rf[0] + "." + rf[1]] = i; });
    const init = fields.map(function (rf) { return String(model.resources[rf[0]].fields[rf[1]]); });
    const effects = Array.from(new Set([].concat.apply([], inst.map(function (x) { return x[1].filter(function (s) { return s.op === "effect"; }).map(function (s) { return s.effect; }); })))).sort();
    const eIdx = {}; effects.forEach(function (e, i) { eIdx[e] = i; });
    const n = inst.length;
    const key = function (st) { return JSON.stringify(st); };
    const start = { pcs: new Array(n).fill(0), locks: {}, values: init, counts: new Array(effects.length).fill(0), keys: [] };
    const queue = [[start, []]], visited = new Set([key(start)]), violations = {};
    let explored = 0, head = 0;
    function step(st, i) {
      const name = inst[i][0], steps = inst[i][1], pc = st.pcs[i];
      if (pc >= steps.length) return null;
      const s = steps[pc];
      const locks = Object.assign({}, st.locks), values = st.values.slice(), counts = st.counts.slice(), keys = new Set(st.keys);
      let npc = pc + 1;
      if (s.op === "check") { const ix = fIdx[s.resource + "." + s.field]; if (ix !== undefined && s.skip_if && values[ix] === s.skip_if) npc = steps.length; }
      else if (s.op === "write") { const ix = fIdx[s.resource + "." + s.field]; if (ix !== undefined) values[ix] = s.value; }
      else if (s.op === "lock") { if (locks[s.lock] !== undefined && locks[s.lock] !== i) return null; locks[s.lock] = i; }
      else if (s.op === "unlock") { if (locks[s.lock] === i) delete locks[s.lock]; }
      else if (s.op === "effect") {
        if (s.idempotent) { }
        else if (s.key) { const k = s.effect + "|" + s.key; if (!keys.has(k)) { keys.add(k); counts[eIdx[s.effect]] += 1; } }
        else counts[eIdx[s.effect]] += 1;
      }
      const pcs = st.pcs.slice(); pcs[i] = npc;
      if (npc >= steps.length) Object.keys(locks).forEach(function (k) { if (locks[k] === i) delete locks[k]; });
      const sorted = {}; Object.keys(locks).sort().forEach(function (k) { sorted[k] = locks[k]; });
      let label = (s.op + " " + (s.effect || s.lock || (s.resource ? s.resource + "." + s.field : ""))).trim();
      if (s.op === "check" && npc === steps.length && pc + 1 !== steps.length) label += " == " + s.skip_if + " (skip)";
      return [{ pcs: pcs, locks: sorted, values: values, counts: counts, keys: Array.from(keys).sort() }, { actor: name, step: s.idx, op: label, uid: s.uid }, s];
    }
    while (head < queue.length) {
      const item = queue[head++], st = item[0], trace = item[1];
      explored += 1;
      if (explored > maxStates) return { status: "BUDGET", explored: explored, violations: Object.values(violations) };
      let moved = false;
      for (let i = 0; i < n; i++) {
        const res = step(st, i);
        if (!res) continue;
        moved = true;
        const ns = res[0], ev = res[1], s = res[2], nt = trace.concat([ev]);
        if (s.op === "effect" && !s.idempotent) {
          const c = ns.counts[eIdx[s.effect]];
          if (c > 1 && !violations.DOUBLE_EFFECT) violations.DOUBLE_EFFECT = { kind: "DOUBLE_EFFECT", effect: s.effect, count: c, trace: nt };
        }
        const k = key(ns);
        if (!visited.has(k)) { visited.add(k); queue.push([ns, nt]); }
      }
      const done = st.pcs.every(function (pc, i) { return pc >= inst[i][1].length; });
      if (!moved && !done && !violations.DEADLOCK) {
        const waiting = [];
        for (let i = 0; i < n; i++) {
          const steps = inst[i][1];
          if (st.pcs[i] < steps.length && steps[st.pcs[i]].op === "lock") {
            const lk = steps[st.pcs[i]].lock;
            waiting.push(inst[i][0] + " waits for " + lk + " held by " + inst[st.locks[lk]][0]);
          }
        }
        violations.DEADLOCK = { kind: "DEADLOCK", detail: waiting.join("; ") || "no actor can proceed", trace: trace };
      }
    }
    return { status: "DONE", explored: explored, violations: Object.values(violations) };
  }

  async function handle(msg) {
    if (msg.type === "init") {
      m = await import(BASE + "relate.js");
      trap = await import(BASE + "trap.js");
      await m.default({ module_or_path: BASE + "relate_bg.wasm" });
      schema = msg.schema;
      const t0 = performance.now();
      try { primary = await m.RelateDb.open("opfs://" + msg.store); storage = "opfs"; }
      catch (e) { primary = new m.RelateDb(); storage = "memory"; storageNote = String((e && e.message) || e); }
      let reused = false;
      try {
        const meta = run(primary, "MATCH (s:StudioMeta) RETURN s.sha AS sha", null);
        reused = meta.length > 0 && meta[0].sha === msg.sha;
      } catch (e) { reused = false; }
      if (!reused) {
        run(primary, "MATCH (n) DETACH DELETE n", null);
        applySchema(primary);
        hydrate(primary, msg.canonical);
        run(primary, "CREATE (:StudioMeta {sha: $sha, loaded_at: $at})", { sha: msg.sha, at: Date.now() });
      }
      canonicalSnap = snapshotOf(primary);
      const counts = run(primary, "MATCH (n:FP) RETURN count(n) AS nodes", null)[0];
      const relc = run(primary, "MATCH (:FP)-[r]->(:FP) RETURN count(r) AS rels", null)[0];
      return { storage: storage, note: storageNote, reused: reused, nodes: counts.nodes, rels: relc.rels, ms: performance.now() - t0 };
    }
    if (msg.type === "verify") {
      const t0 = performance.now();
      const db = fork();
      applyDelta(db, msg.delta);
      const t1 = performance.now();
      let same = 0; const diffs = [];
      msg.trace.forEach(function (t, i) {
        let rows;
        try { rows = run(db, t.q, encProps(t.p, t.pf)); } catch (e) { diffs.push({ i: i, q: t.q.trim().split("\n")[0].slice(0, 90), error: String(e.message || e) }); return; }
        if (sameRows(rows, t.rows)) same += 1;
        else diffs.push({ i: i, q: t.q.trim().split("\n")[0].slice(0, 90), wasm: rows.length, native: t.rows.length });
      });
      const t2 = performance.now();
      const nodes = run(db, "MATCH (n:FP) RETURN count(n) AS n", null)[0].n;
      db.free();
      return { fork_ms: t1 - t0, gates_ms: t2 - t1, queries: msg.trace.length, same: same, diffs: diffs.slice(0, 5), fork_nodes: nodes };
    }
    if (msg.type === "workflow") {
      if (!yaml) yaml = await import(YAML_URL);
      const spec = yaml.load(msg.text);
      if (!spec || !spec.id || !spec.actors) throw new Error("a workflow needs an id and actors");
      const t0 = performance.now();
      const db = fork();
      const rows = workflowRows(spec, "proposed");
      hydrate(db, rows);
      const model = loadModel(db, spec.id, "proposed");
      const t1 = performance.now();
      const res = explore(model, msg.maxStates || 50000);
      const t2 = performance.now();
      db.free();
      return { id: spec.id, result: res, fork_ms: t1 - t0, search_ms: t2 - t1, instances: model.actors.reduce(function (a, x) { return a + x.instances; }, 0) };
    }
    if (msg.type === "cypher") {
      const t0 = performance.now();
      const db = fork();
      const env = JSON.parse(db.execute(msg.query, null));
      db.free();
      return { env: env, ms: performance.now() - t0 };
    }
    throw new Error("unknown request " + msg.type);
  }

  self.onmessage = async function (e) {
    const msg = e.data;
    try { self.postMessage({ id: msg.id, ok: true, data: await handle(msg) }); }
    catch (err) {
      const isTrap = trap && trap.isWasmTrap ? trap.isWasmTrap(err) : false;
      self.postMessage({ id: msg.id, ok: false, trap: isTrap, error: String((err && err.message) || err) });
    }
  };
}

const STATUS_COLOR = { SAFE: "#3fb98a", WARN: "#cdb85a", INCOMPLETE: "#5fb0cc", BLOCK: "#e5534b" };

function h(tag, attrs, kids) {
  const n = document.createElement(tag);
  Object.entries(attrs || {}).forEach(function (kv) {
    if (kv[0] === "text") n.textContent = kv[1]; else if (kv[0] === "html") n.innerHTML = kv[1]; else n.setAttribute(kv[0], kv[1]);
  });
  (kids || []).forEach(function (k) { if (k) n.appendChild(k); });
  return n;
}
const fmt = function (ms) { return (ms < 10 ? ms.toFixed(1) : ms.toFixed(0)) + " ms"; };

window.FORKPROOF_STUDIO_BOOT = function (rid) {
  const root = document.getElementById(rid);
  const data = JSON.parse(document.getElementById(rid + "-data").textContent);
  const S = data.studio;
  const BASE = "https://cdn.jsdelivr.net/npm/@relate/relate-wasm@" + S.relate_wasm + "/";
  const YAML_URL = "https://cdn.jsdelivr.net/npm/js-yaml@4.1.0/dist/js-yaml.mjs";
  let worker = null, seq = 0, pending = {}, ready = null, engineInfo = null;
  const statusEl = h("p", { "class": "fp-engine", role: "status", "aria-live": "polite", text: "Starting Relate WASM in a dedicated worker" });

  function spawn() {
    const src = "(" + workerMain.toString() + ")(" + JSON.stringify(BASE) + ", " + JSON.stringify(YAML_URL) + ");";
    worker = new Worker(URL.createObjectURL(new Blob([src], { type: "text/javascript" })), { type: "module" });
    worker.onmessage = function (e) {
      const p = pending[e.data.id]; if (!p) return;
      delete pending[e.data.id]; clearTimeout(p.timer);
      if (e.data.ok) p.resolve(e.data.data);
      else {
        if (e.data.trap) { restart("The WASM instance trapped and was replaced"); }
        p.reject(new Error(e.data.error));
      }
    };
    worker.onerror = function (e) { statusEl.textContent = "Worker failed to start: " + (e.message || "unknown error"); };
    ready = call({ type: "init", canonical: S.canonical, schema: S.schema, sha: S.canonical_sha, store: S.store }, 120000).then(function (info) {
      engineInfo = info;
      const where = info.storage === "opfs"
        ? "canonical store opfs://" + S.store + (info.reused ? ", reopened from an earlier visit" : ", written to OPFS")
        : "canonical store in :memory: (OPFS unavailable here: " + info.note + ")";
      statusEl.textContent = "Relate WASM " + S.relate_wasm + " in a dedicated worker; " + where + "; " +
        info.nodes + " nodes and " + info.rels + " relationships ready in " + fmt(info.ms) + ".";
      statusEl.dataset.state = "ready";
      return info;
    }).catch(function (err) {
      statusEl.textContent = "Could not start the browser engine: " + err.message + ". The report above still works without it.";
      statusEl.dataset.state = "error";
      throw err;
    });
  }
  function restart(reason) {
    try { worker.terminate(); } catch (e) { }
    Object.values(pending).forEach(function (p) { clearTimeout(p.timer); p.reject(new Error(reason)); });
    pending = {};
    statusEl.textContent = reason + "; restarting the engine.";
    spawn();
  }
  function call(msg, timeout) {
    return new Promise(function (resolve, reject) {
      const id = ++seq;
      msg.id = id;
      const timer = setTimeout(function () { restart("A request ran longer than " + (timeout / 1000) + " s and the worker was stopped"); }, timeout || 20000);
      pending[id] = { resolve: resolve, reject: reject, timer: timer };
      worker.postMessage(msg);
    });
  }
  function whenReady(fn) { return ready.then(fn); }

  window.FORKPROOF_EXTEND = function (detail, i, v) {
    const box = h("section", { "class": "fp-live", "aria-label": "Browser re-run" });
    box.appendChild(h("h3", { text: "Re-run this fork in your browser" }));
    box.appendChild(h("p", { "class": "fp-note", text: "Copies the canonical store into a new :memory: database inside the page, applies this proposal, and replays every gate query the native engine ran." }));
    const btn = h("button", { "class": "fp-btn", type: "button", text: "Run fork in browser" });
    const out = h("div", { "class": "fp-live-out", "aria-live": "polite" });
    btn.addEventListener("click", function () {
      btn.disabled = true; out.textContent = "Running in the worker";
      whenReady(function () { return call({ type: "verify", delta: S.forks[i].delta, trace: S.forks[i].trace }, 30000); }).then(function (r) {
        out.innerHTML = "";
        const ok = r.same === r.queries;
        const line = h("p", {});
        line.innerHTML = "Fork of " + r.fork_nodes + " nodes built in <b>" + fmt(r.fork_ms) + "</b>; " + r.queries +
          " gate queries replayed on Relate WASM in <b>" + fmt(r.gates_ms) + "</b>. ";
        const verdict = h("span", { "class": "fp-parity", "data-ok": ok ? "yes" : "no" });
        verdict.textContent = ok ? r.same + " of " + r.queries + " returned exactly the native rows, so the browser reaches the same verdict: " + v.status + "."
          : (r.queries - r.same) + " of " + r.queries + " queries returned different rows from the native engine.";
        line.appendChild(verdict);
        out.appendChild(line);
        r.diffs.forEach(function (d) { out.appendChild(h("pre", { text: JSON.stringify(d) })); });
      }).catch(function (err) { out.textContent = "Browser run failed: " + err.message; })
        .finally(function () { btn.disabled = false; });
    });
    box.appendChild(btn); box.appendChild(out);
    detail.appendChild(box);
  };

  window.FORKPROOF_AFTER_MOUNT = function (rootEl) {
    const top = rootEl.querySelector(".fp-mast");
    top.appendChild(statusEl);

    const lab = h("section", { "class": "fp-panel", "aria-labelledby": rid + "-lab" });
    lab.appendChild(h("h2", { id: rid + "-lab", text: "Workflow lab" }));
    lab.appendChild(h("p", { "class": "fp-note", text: "Edit a workflow and check every interleaving of its actors. Parsing, the graph, and the search all run in this page." }));
    const pick = h("select", { "aria-label": "Workflow" });
    const examples = Object.assign({}, S.workflows, S.workflow_examples);
    Object.keys(examples).forEach(function (k) { pick.appendChild(h("option", { value: k, text: k })); });
    const ta = h("textarea", { "class": "fp-code", rows: "16", spellcheck: "false", "aria-label": "Workflow YAML" });
    pick.addEventListener("change", function () { ta.value = examples[pick.value]; });
    pick.value = Object.keys(S.workflow_examples)[0]; ta.value = examples[pick.value];
    const run = h("button", { "class": "fp-btn", type: "button", text: "Check every interleaving" });
    const res = h("div", { "class": "fp-live-out", "aria-live": "polite" });
    run.addEventListener("click", function () {
      run.disabled = true; res.textContent = "Searching";
      whenReady(function () { return call({ type: "workflow", text: ta.value }, 30000); }).then(function (r) {
        res.innerHTML = "";
        const v = r.result.violations;
        const status = r.result.status === "BUDGET" ? "INCOMPLETE" : (v.length ? "BLOCK" : "SAFE");
        const head = h("p", {});
        head.innerHTML = '<b style="color:' + STATUS_COLOR[status] + '">' + ({ SAFE: "Safe", BLOCK: "Blocked", INCOMPLETE: "Incomplete" })[status] +
          "</b>: " + r.result.explored.toLocaleString("en-US") + " states across " + r.instances + " actor instances, searched in " + fmt(r.search_ms) +
          " after a " + fmt(r.fork_ms) + " fork.";
        res.appendChild(head);
        v.forEach(function (x) {
          res.appendChild(h("p", { text: x.kind === "DOUBLE_EFFECT" ? "Non-idempotent " + x.effect + " runs " + x.count + " times in this interleaving:" : "Deadlock: " + x.detail + ". Interleaving:" }));
          const ol = h("ol", { "class": "fp-trace" });
          x.trace.forEach(function (t) { ol.appendChild(h("li", { text: t.actor + "  " + t.op })); });
          res.appendChild(ol);
        });
      }).catch(function (err) { res.textContent = "Could not check this workflow: " + err.message; })
        .finally(function () { run.disabled = false; });
    });
    lab.appendChild(h("div", { "class": "fp-row" }, [pick, run]));
    lab.appendChild(ta); lab.appendChild(res);

    const con = h("section", { "class": "fp-panel", "aria-labelledby": rid + "-con" });
    con.appendChild(h("h2", { id: rid + "-con", text: "Cypher console" }));
    con.appendChild(h("p", { "class": "fp-note", text: "Runs against a scratch fork of the canonical store, so writes are safe. Pick a preset or press Ctrl+Enter / Cmd+Enter." }));
    const PRESET_QUERIES = [
      ["Metrics & stored units", "MATCH (m:MetricDef)-[:MEASURES]->(c:Column)-[:HAS_PROFILE]->(:ColumnProfile)-[:OBSERVED_UNIT]->(u:UnitSignature)\nOPTIONAL MATCH (m)-[:REPLACED_BY]->(r:MetricDef)\nRETURN m.id AS metric, m.unit AS reported_in, c.fqn AS column, u.code AS stored_in, m.is_deprecated AS deprecated, r.id AS use_instead"],
      ["Join fan-out vs declared", "MATCH (t:JoinTelemetry)-[:MEASURED_JOIN]->(j:JoinRule)\nRETURN j.name AS join_rule, j.declared_card AS declared, t.fanout_max AS max_fanout, round(t.fanout_avg * 100) / 100.0 AS avg_fanout, t.right_orphan_rows AS orphan_rows\nORDER BY t.fanout_max DESC"],
      ["Call-to-sink paths (QPP)", "MATCH p = SHORTEST 1 (f:Function {rev: 'base'})-[:ENTRY_BLOCK|FLOWS_TO|CALLS*0..30]->(:BasicBlock)-[:MUTATES]->(m:StateMutation)\nRETURN f.qualname AS fn, m.kind AS kind, m.call AS sink, size(nodes(p)) AS path_nodes\nORDER BY fn, sink"],
      ["Skill hash pins", "MATCH (sk:AgentSkill)-[d:DEPENDS_ON_REF]->(target:FP)\nRETURN sk.file_path AS skill, d.kind AS kind, d.ref AS ref, left(d.pinned_hash, 8) AS pinned, left(target.sha, 8) AS current"],
      ["Graph inventory", "MATCH (n:FP) UNWIND labels(n) AS lbl WITH lbl WHERE lbl <> 'FP'\nRETURN lbl AS label, count(*) AS nodes\nORDER BY nodes DESC"]
    ];
    const chips = h("div", { "class": "fp-chips", role: "group", "aria-label": "Sample Cypher queries" });
    const q = h("textarea", { "class": "fp-code", rows: "6", spellcheck: "false", "aria-label": "Cypher query" });
    q.value = PRESET_QUERIES[0][1];
    PRESET_QUERIES.forEach(function (item) {
      const chip = h("button", { "class": "fp-chip", type: "button", text: item[0] });
      chip.addEventListener("click", function () { q.value = item[1]; runQuery(); });
      chips.appendChild(chip);
    });
    con.appendChild(chips);
    const qrun = h("button", { "class": "fp-btn", type: "button", text: "Run query" });
    const qout = h("div", { "class": "fp-live-out", "aria-live": "polite" });
    function runQuery() {
      qrun.disabled = true; qout.textContent = "Running";
      whenReady(function () { return call({ type: "cypher", query: q.value }, 20000); }).then(function (r) {
        qout.innerHTML = "";
        if (r.env.error) { qout.appendChild(h("p", { "class": "fp-err", text: r.env.error })); return; }
        qout.appendChild(h("p", { "class": "fp-note", text: r.env.rows.length + " rows in " + fmt(r.ms) + " (including the fork)." }));
        const wrap = h("div", { "class": "fp-table-wrap" });
        const table = h("table", { "class": "fp-table" });
        const cols = r.env.columns || [];
        table.appendChild(h("thead", {}, [h("tr", {}, cols.map(function (c) { return h("th", { text: c, scope: "col" }); }))]));
        const tb = h("tbody");
        r.env.rows.slice(0, 100).forEach(function (row) {
          tb.appendChild(h("tr", {}, cols.map(function (c) { const v = row[c]; return h("td", { text: v === null || v === undefined ? "" : (typeof v === "object" ? JSON.stringify(v) : String(v)) }); })));
        });
        table.appendChild(tb); wrap.appendChild(table); qout.appendChild(wrap);
      }).catch(function (err) { qout.appendChild(h("p", { "class": "fp-err", text: err.message })); })
        .finally(function () { qrun.disabled = false; });
    }
    qrun.addEventListener("click", runQuery);
    q.addEventListener("keydown", function (e) { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); runQuery(); } });
    con.appendChild(q); con.appendChild(h("div", { "class": "fp-row" }, [qrun])); con.appendChild(qout);

    const panels = h("div", { "class": "fp-panels" }, [lab, con]);
    rootEl.appendChild(panels);
  };

  spawn();
  window.FORKPROOF_MOUNT(rid);
};
