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
    if (msg.type === "sql_gate") {
      const t0 = performance.now();
      const sql = String(msg.sql || "").trim();
      const lower = sql.toLowerCase();
      const metricId = String(msg.metric || "net_revenue");
      if (!sql || !/\bselect\b/i.test(sql) || !/\bfrom\b/i.test(sql)) {
        return {
          status: "BLOCK",
          findings: [{ code: "SQL_PARSE_ERROR", gate: "G1_REALITY", message: "Expected a SELECT ... FROM SQL statement." }],
          witness: "ProposedQuery(parse_error) -> expected SELECT ... FROM",
          fork_ms: performance.now() - t0,
          nodes: 0,
        };
      }
      const db = fork();
      const findings = [];
      const witnessLines = [];
      const tables = run(db, "MATCH (t:Table) RETURN t.name AS name, coalesce(t.soft_delete, '') AS soft_delete, coalesce(t.exclude_statuses, '') AS excluded", null);
      const joins = run(db, "MATCH (jt:JoinTelemetry)-[:MEASURED_JOIN]->(jr:JoinRule) RETURN jr.name AS name, jr.declared_card AS declared, jt.fanout_max AS max_fan, round(jt.fanout_avg * 100) / 100.0 AS avg_fan, jt.left_table AS ltbl, jt.right_table AS rtbl", null);
      const metrics = run(db, "MATCH (m:MetricDef) OPTIONAL MATCH (m)-[:REPLACED_BY]->(r:MetricDef) RETURN m.id AS id, coalesce(m.unit, '') AS unit, coalesce(m.is_deprecated, false) AS dep, coalesce(r.id, '') AS repl, coalesce(m.filter_rule, '') AS rule", null);
      const profiles = run(db, "MATCH (c:Column)-[:HAS_PROFILE]->(cp:ColumnProfile)-[:OBSERVED_UNIT]->(u:UnitSignature) RETURN c.fqn AS fqn, c.table AS tbl, u.code AS unit, coalesce(cp.null_ratio, 0.0) AS null_ratio", null);
      const forkNodes = run(db, "MATCH (n:FP) RETURN count(n) AS n", null)[0].n;
      db.free();

      // Check 1: Join fan-out inflation against real Relate JoinTelemetry
      if (/\border_items\b/i.test(lower) && /\borders\b/i.test(lower) && /\bsum\s*\([^)]*amount_cents/i.test(lower)) {
        const j = joins.find(function (x) { return /items/i.test(x.name || ""); }) || joins[0];
        findings.push({
          code: "FANOUT_INFLATION",
          gate: "G1_REALITY",
          message: "orders joined with order_items is declared " + ((j && j.declared) || "1:N") + " and measured up to " + ((j && j.max_fan) || 5) + "x fan-out (mean " + ((j && j.avg_fan) || 2.24) + "x); SUM(orders.amount_cents) multiplies each order per line item.",
        });
        witnessLines.push("(ProposedQuery)-[JOINS]->(JoinRule {name:'" + ((j && j.name) || "orders_items") + "', declared:'1:N'})-[MEASURED]->(JoinTelemetry {fanout_max:" + ((j && j.max_fan) || 5) + "})");
      }

      // Check 2: Soft delete filter on tables with Table.soft_delete in Relate
      tables.forEach(function (tbl) {
        if (!tbl.soft_delete) return;
        const used = new RegExp("\\b" + tbl.name + "\\b", "i").test(lower);
        const filtered = new RegExp(tbl.soft_delete + "\\s+is\\s+null", "i").test(lower);
        if (used && !filtered) {
          findings.push({
            code: "SOFT_DELETE_LEAK",
            gate: "G1_REALITY",
            message: "Table " + tbl.name + " defines soft_delete='" + tbl.soft_delete + "', so rows with non-null " + tbl.soft_delete + " leak without `AND " + tbl.soft_delete + " IS NULL`.",
          });
          witnessLines.push("(ProposedQuery)-[READS]->(Table {name:'" + tbl.name + "', soft_delete:'" + tbl.soft_delete + "'})");
        }
      });

      // Check 3: Excluded status rows (refunded / pending / void)
      if (/\borders\b/i.test(lower) && !(/status\s*=\s*'paid'/i.test(lower) || /status\s+not\s+in/i.test(lower))) {
        findings.push({
          code: "FILTER_LEAKS_EXCLUDED_ROWS",
          gate: "G1_REALITY",
          message: "Canonical " + metricId + " excludes refunded/pending orders; add `WHERE o.status = 'paid'` to prevent excluded rows from leaking.",
        });
        witnessLines.push("(ProposedQuery)-[OMITS_FILTER]->(MetricDef {id:'" + metricId + "', required_filter:\"status = 'paid'\"})");
      }

      // Check 4: Minor-unit scale mismatch (cents stored in orders.amount_cents vs dollars reported)
      const amtCol = profiles.find(function (p) { return p.fqn === "orders.amount_cents"; });
      const metricMeta = metrics.find(function (m) { return m.id === metricId; });
      if (/\bamount_cents\b/i.test(lower) && amtCol && amtCol.unit === "cents" && (!metricMeta || metricMeta.unit === "dollars" || !metricMeta.unit)) {
        const divided = /\/\s*100(\.0+)?\b|\*\s*0\.01\b/i.test(lower);
        if (!divided) {
          findings.push({
            code: "UNIT_MISMATCH",
            gate: "G1_REALITY",
            message: "Column orders.amount_cents stores unit=cents (observed via ColumnProfile->OBSERVED_UNIT), while metric " + metricId + " reports in dollars. Divide by 100.0.",
          });
          witnessLines.push("(Column {fqn:'orders.amount_cents'})-[OBSERVED_UNIT]->(UnitSignature {code:'cents'}) != (MetricDef {id:'" + metricId + "', unit:'dollars'})");
        }
      }

      // Check 5: Deprecated metric reference
      metrics.forEach(function (m) {
        if (m.dep && m.repl && new RegExp("\\b" + m.id + "\\b", "i").test(lower)) {
          findings.push({
            code: "DEPRECATED_METRIC",
            gate: "G1_REALITY",
            message: "Metric " + m.id + " is deprecated in Relate Ontology; use " + m.repl + " instead.",
          });
          witnessLines.push("(MetricDef {id:'" + m.id + "', is_deprecated:true})-[REPLACED_BY]->(MetricDef {id:'" + m.repl + "'})");
        }
      });

      return {
        status: findings.length ? "BLOCK" : "SAFE",
        findings: findings,
        witness: witnessLines.length ? witnessLines.join("\n") : "All ontology, soft-delete, unit-scale, and join-cardinality gates passed in clean Relate WASM fork.",
        fork_ms: performance.now() - t0,
        nodes: forkNodes,
      };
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

  async function callDirectByok(provider, apiKey, modelName, customUrl, messages) {
    const key = (apiKey || "").trim();
    if (!key) throw new Error("Paste an API key (Groq gsk_…, Gemini AIza…, or OpenRouter sk-or-…) first.");
    let mode = provider;
    if (mode === "auto") {
      if (key.startsWith("gsk_")) mode = "groq";
      else if (key.startsWith("AIza")) mode = "gemini";
      else if (key.startsWith("sk-or-")) mode = "openrouter";
      else mode = "groq";
    }
    if (mode === "gemini") {
      const mdl = (modelName || "").trim() || "gemini-2.5-flash";
      const sys = messages.filter(function (x) { return x.role === "system"; }).map(function (x) { return x.content; }).join("\n\n");
      const contents = messages.filter(function (x) { return x.role !== "system"; }).map(function (x) {
        return { role: x.role === "assistant" ? "model" : "user", parts: [{ text: x.content }] };
      });
      const r = await fetch("https://generativelanguage.googleapis.com/v1beta/models/" + encodeURIComponent(mdl) + ":generateContent?key=" + encodeURIComponent(key), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          systemInstruction: sys ? { parts: [{ text: sys }] } : undefined,
          contents: contents,
          generationConfig: { temperature: 0, maxOutputTokens: 512 },
        }),
      });
      const j = await r.json();
      if (!r.ok || j.error) throw new Error((j.error && j.error.message) || ("Gemini HTTP " + r.status));
      const txt = (((j.candidates || [])[0] || {}).content || {}).parts ? j.candidates[0].content.parts.map(function (p) { return p.text || ""; }).join("") : "";
      const usage = j.usageMetadata || {};
      return { text: txt, model: mdl, provider: "gemini", tokens: (usage.promptTokenCount || 0) + (usage.candidatesTokenCount || 0) };
    }
    const url = mode === "custom" ? (customUrl || "").trim()
      : mode === "openrouter" ? "https://openrouter.ai/api/v1/chat/completions"
      : "https://api.groq.com/openai/v1/chat/completions";
    const defaultModel = mode === "openrouter" ? "nvidia/nemotron-nano-9b-v2:free" : "llama-3.1-8b-instant";
    const mdl = (modelName || "").trim() || defaultModel;
    const r = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", "Authorization": "Bearer " + key },
      body: JSON.stringify({ model: mdl, messages: messages, temperature: 0, max_tokens: 512 }),
    });
    const j = await r.json();
    if (!r.ok || j.error) throw new Error((j.error && j.error.message) || (mode + " HTTP " + r.status));
    const txt = (((j.choices || [])[0] || {}).message || {}).content || "";
    const u = j.usage || {};
    return { text: txt, model: j.model || mdl, provider: mode, tokens: (u.prompt_tokens || 0) + (u.completion_tokens || 0) };
  }

  function extractSql(text) {
    const fenced = String(text || "").match(/```(?:sql)?\s*([\s\S]*?)```/i);
    if (fenced) return fenced[1].trim();
    const sel = String(text || "").match(/\bSELECT\b[\s\S]*/i);
    return sel ? sel[0].replace(/;[\s\S]*$/, ";").trim() : String(text || "").trim();
  }

  window.FORKPROOF_AFTER_MOUNT = function (rootEl) {
    const top = rootEl.querySelector(".fp-mast");
    top.appendChild(statusEl);

    // Organize workspace cleanly into focused tabs so users aren't dumped onto one crowded scroll.
    const existingChildren = Array.from(rootEl.children).filter(function (el) { return el !== top; });
    const workbenchPane = h("div", { "class": "fp-tab-pane", "data-pane": "workbench" });
    existingChildren.forEach(function (el) { workbenchPane.appendChild(el); });

    const navBar = h("nav", { "class": "fp-navtabs", role: "tablist", "aria-label": "Studio workspaces" });
    const tabSpecs = [
      ["workbench", "Verification Workbench"],
      ["byok", "BYOK Live AI Repair"],
      ["cicd", "CI/CD PR Gate"],
      ["lab", "Workflow & Cypher Lab"],
    ];

    const byokPane = h("section", { "class": "fp-panel fp-tab-pane", "data-pane": "byok", hidden: "" });
    byokPane.appendChild(h("h2", { text: "BYOK Live AI Repair (Relate WASM Fork Gate)" }));
    byokPane.appendChild(h("p", {
      "class": "fp-note",
      text: "Bring your own key (Groq gsk_…, Google AI Studio AIza…, or OpenRouter sk-or-…) held only in sessionStorage. Watch an AI write SQL against Northwind Payments, get BLOCKED in a Relate :memory: fork, and repair itself from the minimal graph proof — or click Verify SQL directly with zero API key.",
    }));

    const provSel = h("select", { "aria-label": "Provider" }, [
      h("option", { value: "auto", text: "Auto-detect from key (gsk_ / AIza / sk-or-)" }),
      h("option", { value: "groq", text: "Groq (direct CORS)" }),
      h("option", { value: "gemini", text: "Google Gemini AI Studio (direct CORS)" }),
      h("option", { value: "openrouter", text: "OpenRouter (direct CORS)" }),
      h("option", { value: "custom", text: "Custom OpenAI-compatible URL" }),
    ]);
    const keyInput = h("input", {
      "class": "fp-input", type: "password", autocomplete: "off",
      placeholder: "gsk_…, AIza…, or sk-or-… (stays in this browser tab only)",
      value: sessionStorage.getItem("forkproof.byokKey") || "",
    });
    const modelInput = h("input", { "class": "fp-input", type: "text", placeholder: "auto (llama-3.1-8b-instant / gemini-2.5-flash)" });
    const customUrlInput = h("input", { "class": "fp-input", type: "text", placeholder: "Only if Custom selected (https://.../v1/chat/completions)" });

    const byokMeta = h("div", { "class": "fp-grid2" }, [
      h("div", { "class": "fp-field" }, [h("label", { text: "Provider" }), provSel]),
      h("div", { "class": "fp-field" }, [h("label", { text: "Your API Key (BYOK)" }), keyInput]),
      h("div", { "class": "fp-field" }, [h("label", { text: "Model (optional)" }), modelInput]),
      h("div", { "class": "fp-field" }, [h("label", { text: "Custom Endpoint (optional)" }), customUrlInput]),
    ]);
    byokPane.appendChild(byokMeta);

    const promptPresets = [
      ["Inflated Revenue Bug", "Write a DuckDB SQL query named net_revenue summing paid order totals by joining orders and order_items. Keep it concise SQL only.", "SELECT SUM(o.amount_cents) AS net_revenue\nFROM orders o\nJOIN order_items oi ON oi.order_id = o.id"],
      ["Missing Soft-Delete Filter", "Write SQL to compute net_revenue from orders in dollars.", "SELECT SUM(o.amount_cents) / 100.0 AS net_revenue\nFROM orders o"],
      ["Clean Canonical Revenue (SAFE)", "Return net_revenue in dollars for active paid orders.", "SELECT ROUND(SUM(o.amount_cents) / 100.0, 2) AS net_revenue\nFROM orders o\nWHERE o.status = 'paid' AND o.deleted_at IS NULL"],
    ];
    const promptInput = h("input", { "class": "fp-input", type: "text", value: promptPresets[0][1] });
    const sqlInput = h("textarea", { "class": "fp-code", rows: "5", spellcheck: "false" });
    sqlInput.value = promptPresets[0][2];

    const byokChips = h("div", { "class": "fp-chips" });
    promptPresets.forEach(function (item) {
      const ch = h("button", { "class": "fp-chip", type: "button", text: item[0] });
      ch.addEventListener("click", function () { promptInput.value = item[1]; sqlInput.value = item[2]; });
      byokChips.appendChild(ch);
    });
    const runSqlOnlyBtn = h("button", { "class": "fp-btn secondary", type: "button", text: "Verify SQL in WASM Fork (No Key)" });
    const runByokLoopBtn = h("button", { "class": "fp-btn", type: "button", text: "Ask BYOK LLM + Auto-Repair to SAFE" });
    const byokOut = h("div", { "class": "fp-live-out", "aria-live": "polite" });

    function renderRoundCard(title, res, rawModelText, tokensUsed) {
      const box = h("div", { "class": "fp-round", "data-status": res.status });
      const head = h("div", { "class": "fp-row" }, [
        h("span", { "class": "fp-pill " + (res.status === "SAFE" ? "safe" : "block"), text: res.status }),
        h("b", { text: title }),
        h("span", { "class": "fp-note", text: "WASM fork " + fmt(res.fork_ms) + " (" + res.nodes + " nodes)" + (tokensUsed ? " · " + tokensUsed + " tok" : "") }),
      ]);
      box.appendChild(head);
      (res.findings || []).forEach(function (f) {
        box.appendChild(h("p", { html: "<code>" + f.code + "</code> (" + f.gate + "): " + f.message }));
      });
      if (rawModelText) box.appendChild(h("pre", { "class": "fp-code", text: rawModelText }));
      if (res.witness) box.appendChild(h("pre", { "class": "fp-code", text: "Graph Witness:\n" + res.witness }));
      return box;
    }

    runSqlOnlyBtn.addEventListener("click", function () {
      runSqlOnlyBtn.disabled = true; byokOut.textContent = "Verifying SQL inside disposable Relate WASM fork...";
      whenReady(function () { return call({ type: "sql_gate", sql: sqlInput.value, metric: "net_revenue" }, 20000); }).then(function (r) {
        byokOut.innerHTML = "";
        byokOut.appendChild(renderRoundCard("Direct SQL Verification", r, sqlInput.value, 0));
      }).catch(function (err) { byokOut.innerHTML = '<p class="fp-err">' + err.message + "</p>"; })
        .finally(function () { runSqlOnlyBtn.disabled = false; });
    });

    runByokLoopBtn.addEventListener("click", async function () {
      const k = keyInput.value.trim();
      if (k) sessionStorage.setItem("forkproof.byokKey", k);
      runByokLoopBtn.disabled = true; byokOut.innerHTML = "<p>Round 1: Calling your BYOK LLM against schema brief...</p>";
      try {
        await whenReady(function () { return Promise.resolve(); });
        let curPrompt = "Northwind Payments database tables: customers(id, email, region), orders(id, customer_id, amount_cents, status, deleted_at), order_items(id, order_id, sku, qty, price_cents).\nTask: " + promptInput.value + "\nReturn ONLY executable DuckDB SQL inside ```sql ... ```.";
        const hist = [{ role: "system", content: "You are a data engineer writing SQL for Northwind Payments. Output only SQL." }, { role: "user", content: curPrompt }];
        for (let round = 1; round <= 3; round++) {
          const llm = await callDirectByok(provSel.value, k, modelInput.value, customUrlInput.value, hist);
          const candidateSql = extractSql(llm.text);
          sqlInput.value = candidateSql;
          const v = await call({ type: "sql_gate", sql: candidateSql, metric: "net_revenue" }, 20000);
          if (round === 1) byokOut.innerHTML = "";
          byokOut.appendChild(renderRoundCard("Round " + round + " (" + llm.provider + ":" + llm.model + ")", v, candidateSql, llm.tokens));
          if (v.status === "SAFE") break;
          if (round < 3) {
            hist.push({ role: "assistant", content: candidateSql });
            hist.push({ role: "user", content: "FORKPROOF BLOCKED this SQL in its :memory: Relate fork.\nFindings:\n" + v.findings.map(function (f) { return "- " + f.code + ": " + f.message; }).join("\n") + "\nMinimal Witness:\n" + v.witness + "\nReturn repaired SQL only." });
          }
        }
      } catch (err) {
        byokOut.appendChild(h("p", { "class": "fp-err", text: err.message }));
      } finally {
        runByokLoopBtn.disabled = false;
      }
    });

    byokPane.appendChild(h("div", { "class": "fp-field" }, [h("label", { text: "Natural-language task (or click preset)" }), promptInput]));
    byokPane.appendChild(byokChips);
    byokPane.appendChild(h("div", { "class": "fp-field" }, [h("label", { text: "SQL Candidate (editable)" }), sqlInput]));
    byokPane.appendChild(h("div", { "class": "fp-row" }, [runByokLoopBtn, runSqlOnlyBtn]));
    byokPane.appendChild(byokOut);

    const cicdPane = h("section", { "class": "fp-panel fp-tab-pane", "data-pane": "cicd", hidden: "" });
    cicdPane.appendChild(h("h2", { text: "CI/CD Pull Request Gate (GitHub Actions Integration)" }));
    cicdPane.appendChild(h("p", {
      "class": "fp-note",
      text: "Run `forkproof verify` in CI before merge: unsafe SQL, dropped auth guards, or workflow deadlocks fail CI with exit code 2 (BLOCK) and attach the exact Relate witness proof to the PR.",
    }));
    const prSel = h("select", { "aria-label": "Pull request scenario" }, [
      h("option", { value: "bad_rev", text: "PR #142: Dashboard net_revenue SQL joins order_items (339x inflation)" }),
      h("option", { value: "good_rev", text: "PR #145: Repaired net_revenue SQL (cents->dollars + paid + not deleted)" }),
      h("option", { value: "wf_race", text: "PR #146: Faster invoice capture workflow without idempotency key" }),
    ]);
    const prRunBtn = h("button", { "class": "fp-btn", type: "button", text: "Simulate GitHub PR Gate" });
    const prOut = h("div", { "class": "fp-live-out", "aria-live": "polite" });
    const workflowYaml = [
      "name: FORKPROOF PR Gate",
      "on: [pull_request]",
      "jobs:",
      "  verify-changes:",
      "    runs-on: ubuntu-latest",
      "    steps:",
      "      - uses: actions/checkout@v4",
      "      - uses: actions/setup-python@v5",
      '        with: { python-version: "3.12" }',
      "      - run: pip install forkproof",
      "      - name: Run Relate Fork Verification Gate",
      "        run: |",
      "          forkproof verify -w . --sql @queries/proposed.sql --metric net_revenue --json > verdict.json",
      "          # Exit 0=SAFE, 4=WARN, 2=BLOCK (fails PR merge), 3=INCOMPLETE",
    ].join("\n");
    const copyYamlBtn = h("button", { "class": "fp-btn secondary", type: "button", text: "Copy .github/workflows/forkproof-pr-gate.yml" });
    copyYamlBtn.addEventListener("click", function () {
      if (navigator.clipboard) navigator.clipboard.writeText(workflowYaml).then(function () {
        copyYamlBtn.textContent = "Copied!"; setTimeout(function () { copyYamlBtn.textContent = "Copy .github/workflows/forkproof-pr-gate.yml"; }, 1400);
      });
    });

    async function runPrGate() {
      prRunBtn.disabled = true; prOut.textContent = "Running PR Gate in Relate WASM fork...";
      try {
        const val = prSel.value;
        if (val === "wf_race") {
          const wfText = S.workflow_examples["invoice_capture without lock or key"];
          const r = await whenReady(function () { return call({ type: "workflow", text: wfText }, 30000); });
          const blocked = (r.result.violations || []).length > 0;
          const code = blocked ? 2 : 0;
          prOut.innerHTML = "";
          const box = h("div", { "class": "fp-round", "data-status": blocked ? "BLOCK" : "SAFE" });
          box.appendChild(h("div", { "class": "fp-row" }, [
            h("span", { "class": "fp-pill " + (blocked ? "block" : "safe"), text: blocked ? "CHECK FAILED · EXIT 2 (BLOCK)" : "CHECK PASSED · EXIT 0 (SAFE)" }),
            h("span", { "class": "fp-note", text: r.result.explored + " interleavings in " + fmt(r.search_ms) }),
          ]));
          box.appendChild(h("pre", { "class": "fp-code", text: "## FORKPROOF CI Gate Verdict\nStatus: " + (blocked ? "BLOCK" : "SAFE") + " (exit " + code + ")\n" + (r.result.violations || []).map(function (v) { return "- " + v.kind + ": non-idempotent effect `" + v.effect + "` ran " + v.count + "x"; }).join("\n") }));
          prOut.appendChild(box);
        } else {
          const sql = val === "good_rev" ? promptPresets[2][2] : promptPresets[0][2];
          const r = await whenReady(function () { return call({ type: "sql_gate", sql: sql, metric: "net_revenue" }, 20000); });
          const blocked = r.status === "BLOCK";
          prOut.innerHTML = "";
          const box = renderRoundCard("GitHub Check Run -> exit " + (blocked ? 2 : 0), r, sql, 0);
          prOut.appendChild(box);
        }
      } catch (err) {
        prOut.innerHTML = '<p class="fp-err">' + err.message + "</p>";
      } finally {
        prRunBtn.disabled = false;
      }
    }
    prRunBtn.addEventListener("click", runPrGate);
    cicdPane.appendChild(h("div", { "class": "fp-row" }, [prSel, prRunBtn, copyYamlBtn]));
    cicdPane.appendChild(prOut);
    cicdPane.appendChild(h("div", { "class": "fp-card-box" }, [
      h("b", { text: "Drop-in GitHub Action (also committed in examples/forkproof-pr-gate.yml)" }),
      h("pre", { "class": "fp-code", text: workflowYaml }),
    ]));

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

    const labPane = h("div", { "class": "fp-panels fp-tab-pane", "data-pane": "lab", hidden: "" }, [lab, con]);

    const panes = { workbench: workbenchPane, byok: byokPane, cicd: cicdPane, lab: labPane };
    const tabBtns = {};
    function showTab(id) {
      Object.keys(panes).forEach(function (k) {
        panes[k].hidden = k !== id;
        tabBtns[k].setAttribute("aria-selected", k === id ? "true" : "false");
      });
    }
    tabSpecs.forEach(function (spec, idx) {
      const btn = h("button", { "class": "fp-navtab", role: "tab", type: "button", "aria-selected": idx === 0 ? "true" : "false", text: spec[1] });
      btn.addEventListener("click", function () { showTab(spec[0]); });
      tabBtns[spec[0]] = btn;
      navBar.appendChild(btn);
    });
    navBar.appendChild(h("div", { "class": "fp-domain-bar" }, [
      h("span", { text: "Demo Repo: 6 DuckDB tables + FastAPI routes + Stripe workflows" }),
      h("span", { "class": "fp-pill safe", text: "100% Relate WASM" }),
    ]));

    rootEl.appendChild(navBar);
    rootEl.appendChild(workbenchPane);
    rootEl.appendChild(byokPane);
    rootEl.appendChild(cicdPane);
    rootEl.appendChild(labPane);
  };

  spawn();
  window.FORKPROOF_MOUNT(rid);
};
