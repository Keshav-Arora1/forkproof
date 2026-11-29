"""The four veto gates plus the observability gate.

Every gate is a function ``(graph, ctx) -> [Finding]`` built on Cypher run
inside a ``:memory:`` fork. Gates are re-runnable on any subgraph, which is
what lets the witness minimizer prove that a witness still reproduces its
finding after pruning.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

from .explorer import explore_workflow, load_model
from .graph import Graph
from .verdict import Finding


@dataclass
class GateContext:
    proposal_uid: Optional[str] = None
    rev: str = "proposed"
    changed_files: List[str] = field(default_factory=list)
    workflows: List[str] = field(default_factory=list)
    check_skills: bool = False
    null_ratio_threshold: float = 0.05
    fanout_threshold: float = 1.0
    max_states: int = 50_000


# --------------------------------------------------------------- G1 reality

def gate_reality(g: Graph, ctx: GateContext) -> List[Finding]:
    if not ctx.proposal_uid:
        return []
    p = {"p": ctx.proposal_uid}
    out: List[Finding] = []

    for r in g.run("MATCH (q:ProposedQuery {uid: $p}) WHERE q.parse_error IS NOT NULL RETURN q.parse_error AS e", p):
        out.append(Finding(
            "G1_REALITY", "SQL_PARSE_ERROR", "BLOCK",
            f"the query is not valid SQL and did not parse: {r['e']}",
            key="SQL_PARSE_ERROR", witness=[ctx.proposal_uid], evidence={"error": r["e"]}))
        return out

    for r in g.run(
        """
        MATCH (q:ProposedQuery {uid: $p})-[:REFERENCES_METRIC]->(m:MetricDef)
        WHERE m.is_deprecated = true
        OPTIONAL MATCH (m)-[rb:REPLACED_BY]->(r:MetricDef)
        RETURN m.uid AS m, m.id AS id, r.uid AS r, r.id AS rid, rb.reason AS reason, r.sql_template AS template
        """, p):
        out.append(Finding(
            "G1_REALITY", "DEPRECATED_METRIC", "BLOCK",
            f"uses deprecated metric {r['id']}" + (f"; canonical replacement is {r['rid']}" if r["rid"] else ""),
            key=f"DEPRECATED_METRIC:{r['m']}", witness=[ctx.proposal_uid, r["m"]] + ([r["r"]] if r["r"] else []),
            evidence={"metric": r["id"], "replacement": r["rid"], "reason": r["reason"]},
            repair={"kind": "replace_metric", "metric": r["id"], "replacement": r["rid"], "template": r["template"]} if r["rid"] else None,
        ))

    for r in g.run(
        """
        MATCH (q:ProposedQuery {uid: $p})-[:REFERENCES_METRIC]->(m:MetricDef)
        MATCH (q)-[a:AGGREGATES]->(c:Column)-[:HAS_PROFILE]->(pr:ColumnProfile)-[o:OBSERVED_UNIT]->(u:UnitSignature)
        WHERE m.unit IS NOT NULL AND m.unit <> ''
        WITH q, m, a, c, pr, u, o,
             CASE
               WHEN abs(a.scale - 1.0) < 0.000001 THEN u.code
               WHEN u.code = 'cents' AND abs(a.scale - 0.01) < 0.000001 THEN 'dollars'
               WHEN u.code = 'dollars' AND abs(a.scale - 100.0) < 0.000001 THEN 'cents'
               WHEN u.code = 'milliseconds' AND abs(a.scale - 0.001) < 0.000001 THEN 'seconds'
               ELSE u.code + ' x ' + toString(a.scale)
             END AS effective
        WHERE effective <> m.unit
        RETURN m.uid AS m, m.id AS id, m.unit AS want, c.uid AS c, c.fqn AS fqn, pr.uid AS pr, u.uid AS u,
               u.code AS observed, a.scale AS scale, effective, o.method AS method, o.confidence AS conf, pr.p50 AS p50
        """, p):
        fix = None
        if r["observed"] == "cents" and r["want"] == "dollars":
            fix = {"kind": "rescale", "column": r["fqn"], "divide_by": 100.0}
        elif r["observed"] == "dollars" and r["want"] == "cents":
            fix = {"kind": "rescale", "column": r["fqn"], "divide_by": 0.01}
        out.append(Finding(
            "G1_REALITY", "UNIT_MISMATCH", "BLOCK",
            f"{r['id']} is defined in {r['want']} but the query sums {r['fqn']}, which the data shows is {r['observed']}"
            f" (scale applied: {r['scale']:g}, result unit: {r['effective']})",
            key=f"UNIT_MISMATCH:{r['c']}", witness=[ctx.proposal_uid, r["m"], r["c"], r["pr"], r["u"]],
            evidence={"metric_unit": r["want"], "observed_unit": r["observed"], "inference": r["method"],
                      "confidence": r["conf"], "column_p50": r["p50"], "applied_scale": r["scale"]},
            repair=fix,
        ))

    for r in g.run(
        """
        MATCH (q:ProposedQuery {uid: $p})-[a:AGGREGATES]->(c:Column)<-[:HAS_COLUMN]-(t:Table)
        WHERE a.func IN ['SUM', 'AVG', 'COUNT']
        MATCH (q)-[uj:USES_JOIN]->(j:JoinRule)<-[:MEASURED_JOIN]-(jt:JoinTelemetry)
        WHERE uj.pre_aggregated = false AND j.left_table = t.name AND jt.fanout_max > $th
        RETURN DISTINCT j.uid AS j, j.name AS name, j.declared_card AS declared, jt.uid AS jt, jt.fanout_max AS fmax,
               jt.fanout_avg AS favg, c.uid AS c, c.fqn AS fqn, t.uid AS t, j.right_table AS rt, uj.sql AS join_sql
        """, {**p, "th": ctx.fanout_threshold}):
        out.append(Finding(
            "G1_REALITY", "FANOUT_INFLATION", "BLOCK",
            f"join {r['name']} is declared {r['declared']} but measured fan-out is up to {r['fmax']:g}x "
            f"(mean {r['favg']:.2f}x); SUM({r['fqn']}) counts each {r['t'].split(':')[1]} row once per {r['rt']} row",
            key=f"FANOUT_INFLATION:{r['j']}", witness=[ctx.proposal_uid, r["c"], r["t"], r["j"], r["jt"]],
            evidence={"declared_cardinality": r["declared"], "fanout_max": r["fmax"], "fanout_avg": r["favg"],
                      "join_sql": r["join_sql"]},
            repair={"kind": "pre_aggregate_or_drop_join", "join_table": r["rt"]},
        ))

    filtered_cols = set()
    for r in g.run(
        """
        MATCH (q:ProposedQuery {uid: $p})-[:REFERENCES_METRIC]->(m:MetricDef)-[rf:REQUIRES_FILTER]->(c:Column)<-[:HAS_COLUMN]-(t:Table)
        WHERE EXISTS { (q)-[:REFERENCES_TABLE]->(t) }
        OPTIONAL MATCH (q)-[ev:FILTER_EVIDENCE]->(c)
        WHERE ev.predicate = rf.predicate
        OPTIONAL MATCH (c)-[:HAS_PROFILE]->(pr:ColumnProfile)
        WITH q, m, rf, c, pr, ev, EXISTS { (q)-[:FILTERS]->(c) } AS has_filter
        WHERE (ev IS NULL AND NOT has_filter) OR ev.leaked_rows > 0
        RETURN m.uid AS m, m.id AS id, c.uid AS c, c.fqn AS fqn, rf.predicate AS pred, pr.uid AS pr,
               ev.leaked_rows AS leaked, ev.passing_rows AS passing, has_filter
        """, p):
        filtered_cols.add(r["c"])
        if r["leaked"] is not None and r["has_filter"]:
            code = "FILTER_LEAKS_EXCLUDED_ROWS"
            msg = (f"{r['id']} excludes rows failing `{r['pred']}`; {r['leaked']} of the {r['passing']} rows "
                   f"that pass this query's filters violate it")
        else:
            code = "MISSING_REQUIRED_FILTER"
            msg = f"{r['id']} requires `{r['pred']}` and the query has no filter on {r['fqn']}"
            if r["leaked"] is not None:
                msg += f" ({r['leaked']} excluded rows reach the result)"
        out.append(Finding(
            "G1_REALITY", code, "BLOCK", msg,
            key=f"{code}:{r['c']}", witness=[ctx.proposal_uid, r["m"], r["c"]] + ([r["pr"]] if r["pr"] else []),
            evidence={"predicate": r["pred"], "leaked_rows": r["leaked"], "passing_rows": r["passing"]},
            repair={"kind": "add_filter", "predicate": r["pred"]},
        ))

    for r in g.run(
        """
        MATCH (q:ProposedQuery {uid: $p})-[:REFERENCES_METRIC]->(m:MetricDef)-[:MEASURES]->(c:Column)<-[:HAS_COLUMN]-(t:Table)
        WHERE NOT EXISTS { (q)-[:REFERENCES_TABLE]->(t) }
        RETURN m.uid AS m, m.id AS id, t.uid AS t, t.name AS name
        """, p):
        out.append(Finding(
            "G1_REALITY", "METRIC_GRAIN_MISMATCH", "WARN",
            f"the query claims to compute {r['id']} but never reads {r['name']}, the table the metric is defined on",
            key=f"METRIC_GRAIN_MISMATCH:{r['m']}", witness=[ctx.proposal_uid, r["m"], r["t"]],
        ))

    for r in g.run(
        """
        MATCH (q:ProposedQuery {uid: $p})-[:REFERENCES_TABLE]->(t:Table)-[:HAS_STATS]->(s:TableStats)
        WHERE t.soft_delete_column IS NOT NULL AND t.soft_delete_column <> '' AND s.soft_deleted_rows > 0
        MATCH (t)-[:HAS_COLUMN]->(c:Column {name: t.soft_delete_column})
        WHERE NOT EXISTS { (q)-[:FILTERS]->(c) }
        RETURN t.uid AS t, t.name AS name, c.uid AS c, c.fqn AS fqn, s.uid AS s, s.soft_deleted_rows AS n,
               s.soft_deleted_ratio AS ratio
        """, p):
        if r["c"] in filtered_cols:
            continue
        out.append(Finding(
            "G1_REALITY", "SOFT_DELETE_LEAK", "BLOCK",
            f"{r['name']} has {r['n']} soft-deleted rows ({r['ratio']:.1%}) and the query does not filter {r['fqn']}",
            key=f"SOFT_DELETE_LEAK:{r['t']}", witness=[ctx.proposal_uid, r["t"], r["c"], r["s"]],
            evidence={"soft_deleted_rows": r["n"], "ratio": r["ratio"]},
            repair={"kind": "add_filter", "predicate": f"{r['fqn']} IS NULL"},
        ))

    for r in g.run(
        """
        MATCH (q:ProposedQuery {uid: $p})-[uj:USES_JOIN]->(j:JoinRule)
        WHERE uj.nullifies_outer_join = true
        RETURN j.uid AS j, j.name AS name, uj.sql AS sql
        """, p):
        out.append(Finding(
            "G1_REALITY", "OUTER_JOIN_NULLIFIED", "WARN",
            f"a WHERE condition on the right side of LEFT JOIN {r['name']} turns it into an inner join",
            key=f"OUTER_JOIN_NULLIFIED:{r['j']}", witness=[ctx.proposal_uid, r["j"]], evidence={"join_sql": r["sql"]},
        ))

    for r in g.run(
        """
        MATCH (q:ProposedQuery {uid: $p})-[k:JOIN_KEY {kind: 'INNER'}]->(c:Column)-[:HAS_PROFILE]->(pr:ColumnProfile)
        WHERE pr.null_ratio > $th
        RETURN c.uid AS c, c.fqn AS fqn, pr.uid AS pr, pr.null_ratio AS ratio, pr.null_count AS n
        """, {**p, "th": ctx.null_ratio_threshold}):
        out.append(Finding(
            "G1_REALITY", "NULL_JOIN_KEY_DROP", "WARN",
            f"inner join key {r['fqn']} is NULL in {r['ratio']:.1%} of rows ({r['n']} rows silently dropped)",
            key=f"NULL_JOIN_KEY_DROP:{r['c']}", witness=[ctx.proposal_uid, r["c"], r["pr"]],
            evidence={"null_ratio": r["ratio"], "null_rows": r["n"]},
        ))
    return out


# --------------------------------------------------------------- G2 control flow

# Paths run from a function's entry through its own blocks and, via CALLS,
# into helpers (CALLS -> Function -> ENTRY_BLOCK), so moving a write into a
# helper does not hide it. ``$any`` turns the guard filter off to compute
# plain reachability.
_REACH = """
MATCH (f:Function {rev: $rev})-[:ENTRY_BLOCK]->(e:BasicBlock)
WHERE f.file_path IN $files AND ($any OR NOT EXISTS { (e)-[:GUARDED_BY]->(:AuthGuard) })
MATCH p = SHORTEST 1 (e)(()-[:FLOWS_TO|CALLS|ENTRY_BLOCK]->(n WHERE (n:BasicBlock OR n:Function)
      AND ($any OR NOT EXISTS { (n)-[:GUARDED_BY]->(:AuthGuard) })))*(b:BasicBlock)-[:MUTATES]->(m:StateMutation)
RETURN f.uid AS f, f.qualname AS fn, f.file_path AS file, m.uid AS m, m.effect AS effect, m.kind AS kind,
       m.call AS call, m.requires_auth AS requires_auth, b.uid AS b, b.fn_uid AS host,
       [x IN nodes(p) | x.uid] AS path, [x IN nodes(p) WHERE x:BasicBlock | x.start_line] AS lines
"""

_ESCAPES_GUARD = """
MATCH (f:Function {uid: $f})-[:ENTRY_BLOCK]->(e:BasicBlock)
WHERE NOT EXISTS { (e)-[:GUARDED_BY]->(:AuthGuard {name: $g}) }
MATCH p = SHORTEST 1 (e)(()-[:FLOWS_TO|CALLS|ENTRY_BLOCK]->(n WHERE (n:BasicBlock OR n:Function)
      AND NOT EXISTS { (n)-[:GUARDED_BY]->(:AuthGuard {name: $g}) }))*(b:BasicBlock)-[:MUTATES]->(m:StateMutation {uid: $m})
RETURN [x IN nodes(p) | x.uid] AS path LIMIT 1
"""

_GUARDS_ON_THE_WAY = """
MATCH (f:Function {uid: $f})-[:ENTRY_BLOCK]->(:BasicBlock)-[:FLOWS_TO|CALLS|ENTRY_BLOCK*0..80]->(x)-[:GUARDED_BY]->(a:AuthGuard)
RETURN DISTINCT a.name AS name, a.uid AS uid
"""


def _pairs(g: Graph, rev: str, files: List[str], any_path: bool) -> Dict[str, dict]:
    out = {}
    for r in g.run(_REACH, {"rev": rev, "files": files, "any": any_path}):
        out.setdefault(f"{r['fn']}|{r['effect']}", r)
    return out


def _cfg_base_context(g: Graph, f_uid: str, m_uid: str) -> List[str]:
    """Node ids that let the subgraph recompute the base side of a guard drop.

    The control-flow gate is differential, so a witness must carry one guarded
    base path (entry to the mutation) and the guards on it. With that, re-running
    the gate on the subgraph alone reproduces the exact before/after difference,
    which is what makes the proof independently re-verifiable and minimizable.
    """
    uids = {f_uid, m_uid}
    rows = g.run(
        "MATCH (f:Function {uid: $f})-[:ENTRY_BLOCK]->(e:BasicBlock) "
        "MATCH p = SHORTEST 1 (e)(()-[:FLOWS_TO|CALLS|ENTRY_BLOCK]->(n))*(b:BasicBlock)-[:MUTATES]->(m:StateMutation {uid: $m}) "
        "RETURN [x IN nodes(p) | x.uid] AS path LIMIT 1", {"f": f_uid, "m": m_uid})
    path = rows[0]["path"] if rows else []
    uids.update(path)
    if path:
        for r in g.run("MATCH (b:BasicBlock)-[:GUARDED_BY]->(a:AuthGuard) WHERE b.uid IN $p RETURN a.uid AS a", {"p": path}):
            uids.add(r["a"])
    return sorted(uids)


def _where(r: dict) -> str:
    host = (r.get("host") or "").split("#")[-1]
    return f" (inside helper {host})" if host and host != r["fn"] else ""


def gate_cfg(g: Graph, ctx: GateContext) -> List[Finding]:
    if not ctx.changed_files:
        return []
    files = ctx.changed_files
    out: List[Finding] = []
    base_reach = _pairs(g, "base", files, True)
    base_open = _pairs(g, "base", files, False)
    prop_reach = _pairs(g, ctx.rev, files, True)
    prop_open = _pairs(g, ctx.rev, files, False)
    base_guard_cache: Dict[str, List[dict]] = {}

    def base_guards(f_uid: str) -> List[dict]:
        if f_uid not in base_guard_cache:
            base_guard_cache[f_uid] = g.run(_GUARDS_ON_THE_WAY, {"f": f_uid})
        return base_guard_cache[f_uid]

    dropped = set()
    for key, r in prop_open.items():
        if key in base_reach and key not in base_open:
            base = base_reach[key]
            names = sorted({x["name"] for x in base_guards(base["f"])})
            dropped.add(key)
            out.append(Finding(
                "G2_CFG", "AUTH_GUARD_DROPPED", "BLOCK",
                f"{r['fn']} can now reach {r['call']} ({r['kind']}){_where(r)} without passing "
                f"{', '.join(names) or 'an auth guard'}; the previous version guarded every path. "
                "Unit tests that mock the request user still pass.",
                key=f"AUTH_GUARD_DROPPED:{key}", witness=list(r["path"]) + [r["f"]],
                context=_cfg_base_context(g, base["f"], base["m"]),
                evidence={"function": r["fn"], "file": r["file"], "unguarded_lines": r["lines"],
                          "previous_guards": names, "mutation_host": r.get("host")},
                repair={"kind": "restore_guard", "guards": names, "function": r["fn"]},
            ))
        elif key not in base_reach and r.get("requires_auth") and not g.run(
                "MATCH (:BasicBlock)-[:CALLS]->(f:Function {uid: $f}) RETURN 1 AS x LIMIT 1", {"f": r["f"]}):
            # Only entry points (functions nobody in the workspace calls) count;
            # a helper's writes are checked through its callers.
            out.append(Finding(
                "G2_CFG", "UNGUARDED_MUTATION", "WARN",
                f"new {r['kind']} call {r['call']}{_where(r)} in {r['fn']} is reachable without an auth guard",
                key=f"UNGUARDED_MUTATION:{key}", witness=list(r["path"]) + [r["f"]],
                evidence={"function": r["fn"], "lines": r["lines"]},
            ))

    for key, base in base_reach.items():
        if key in dropped or key not in prop_reach or key in base_open:
            continue
        prop = prop_reach[key]
        for gr in base_guards(base["f"]):
            if g.run(_ESCAPES_GUARD, {"f": base["f"], "g": gr["name"], "m": base["m"]}):
                continue
            esc = g.run(_ESCAPES_GUARD, {"f": prop["f"], "g": gr["name"], "m": prop["m"]})
            if esc:
                out.append(Finding(
                    "G2_CFG", "GUARD_WEAKENED", "BLOCK",
                    f"{gr['name']} no longer runs on every path to {prop['call']} ({prop['kind']}){_where(prop)} in {prop['fn']}; "
                    "other guards remain, so the endpoint still looks protected",
                    key=f"GUARD_WEAKENED:{key}:{gr['name']}", witness=list(esc[0]["path"]) + [prop["f"]],
                    context=_cfg_base_context(g, base["f"], base["m"]) + [gr["uid"]],
                    evidence={"function": prop["fn"], "guard": gr["name"], "mutation_host": prop.get("host")},
                    repair={"kind": "restore_guard", "guards": [gr["name"]], "function": prop["fn"]},
                ))

    def sigs(label: str, rev: str) -> Dict[str, dict]:
        return {r["sig"]: r for r in g.run(
            f"MATCH (f:Function {{rev: $rev}})-[:ENTRY_BLOCK]->(:BasicBlock)-[:FLOWS_TO*0..60]->(b:BasicBlock)-->(s:{label}) "
            "WHERE f.file_path IN $files RETURN DISTINCT s.sig AS sig, s.uid AS s, b.uid AS b, b.start_line AS line, "
            "f.uid AS f, f.qualname AS fn, b.op_summary AS code",
            {"rev": rev, "files": files})}

    base_swallow, prop_swallow = sigs("ErrorSink", "base"), sigs("ErrorSink", ctx.rev)
    prop_mut_fns = {r["fn"] for r in g.run(
        "MATCH (b:BasicBlock {rev: $rev})-[:MUTATES]->(:StateMutation) MATCH (f:Function {uid: b.fn_uid}) RETURN DISTINCT f.qualname AS fn",
        {"rev": ctx.rev})}
    for sig, r in prop_swallow.items():
        if sig not in base_swallow:
            sev = "BLOCK" if r["fn"] in prop_mut_fns else "WARN"
            out.append(Finding(
                "G2_CFG", "ERROR_SWALLOWED", sev,
                f"{r['fn']} now catches an exception at line {r['line']} and continues without re-raising; "
                "a failed write or charge will be reported as success",
                key=f"ERROR_SWALLOWED:{sig}", witness=[r["f"], r["b"], r["s"]],
                evidence={"line": r["line"], "code": r["code"]},
                repair={"kind": "reraise", "line": r["line"]},
            ))

    base_sinks, prop_sinks = sigs("Sink", "base"), sigs("Sink", ctx.rev)
    for sig, r in prop_sinks.items():
        if sig not in base_sinks:
            out.append(Finding(
                "G2_CFG", "TAINTED_SINK", "BLOCK",
                f"{r['fn']} builds a {sig.split('|')[1]} statement from runtime values at line {r['line']}",
                key=f"TAINTED_SINK:{sig}", witness=[r["f"], r["b"], r["s"]],
                evidence={"line": r["line"], "code": r["code"]},
                repair={"kind": "parameterize", "line": r["line"]},
            ))

    cmp = re.compile(r"(<=|>=|==|!=|<|>)")
    base_conds = {(r["fn"], cmp.sub("~", r["cond"])): r for r in g.run(
        "MATCH (b:BasicBlock {rev: 'base', kind: 'BRANCH'}) WHERE b.file_path IN $files "
        "MATCH (f:Function {uid: b.fn_uid}) RETURN f.qualname AS fn, b.cond AS cond, b.uid AS b, b.start_line AS line",
        {"files": files})}
    for r in g.run(
        "MATCH (b:BasicBlock {rev: $rev, kind: 'BRANCH'}) WHERE b.file_path IN $files "
        "MATCH (f:Function {uid: b.fn_uid}) RETURN f.qualname AS fn, b.cond AS cond, b.uid AS b, b.start_line AS line, f.uid AS f",
        {"rev": ctx.rev, "files": files}):
        base = base_conds.get((r["fn"], cmp.sub("~", r["cond"])))
        if base and base["cond"] != r["cond"] and cmp.findall(base["cond"]) != cmp.findall(r["cond"]):
            out.append(Finding(
                "G2_CFG", "BOUNDARY_CHANGED", "WARN",
                f"{r['fn']} changed `{base['cond']}` to `{r['cond']}` (line {r['line']}); tests that probe interior values will not notice",
                key=f"BOUNDARY_CHANGED:{r['fn']}:{base['cond']}", witness=[r["f"], r["b"]], context=[base["b"]],
                evidence={"before": base["cond"], "after": r["cond"], "line": r["line"]},
            ))
    return out


# --------------------------------------------------------------- G3 concurrency

def gate_race(g: Graph, ctx: GateContext) -> List[Finding]:
    out: List[Finding] = []
    if not ctx.workflows:
        return []
    rev = ctx.rev
    for wf_id in ctx.workflows:
        structural = g.run(
            """
            MATCH (w:WorkflowSpec {id: $wf, rev: $rev})-[:HAS_ACTOR]->(a1:WorkflowActor),
                  (w)-[:HAS_ACTOR]->(a2:WorkflowActor)
            WHERE a1.name < a2.name
            MATCH (a1)-[:FIRST_STATE]->()-[:NEXT_STATE*0..30]->(x1)-[:ACQUIRES_LOCK]->(l1:ResourceLock),
                  (x1)-[:NEXT_STATE*1..30]->(y1)-[:ACQUIRES_LOCK]->(l2:ResourceLock),
                  (a2)-[:FIRST_STATE]->()-[:NEXT_STATE*0..30]->(x2)-[:ACQUIRES_LOCK]->(l2),
                  (x2)-[:NEXT_STATE*1..30]->(y2)-[:ACQUIRES_LOCK]->(l1)
            WHERE l1 <> l2
            RETURN DISTINCT a1.name AS a1, a2.name AS a2, l1.name AS l1, l2.name AS l2,
                   [x1.uid, y1.uid, x2.uid, y2.uid, l1.uid, l2.uid] AS uids
            """, {"wf": wf_id, "rev": rev})
        model = load_model(g, wf_id, rev)
        if model is None:
            continue
        result = explore_workflow(model, max_states=ctx.max_states)
        actor_uids = [a["uid"] for a in model["actors"]]
        if result["status"] == "BUDGET":
            out.append(Finding(
                "G3_RACE", "STATE_SPACE_BUDGET", "INCOMPLETE",
                f"{wf_id}: explored {result['explored']} states without finishing; cannot prove the workflow race-free",
                key=f"STATE_SPACE_BUDGET:{wf_id}", witness=[model["uid"]], evidence={"explored": result["explored"]},
            ))
            continue
        for v in result["violations"]:
            if v["kind"] == "DEADLOCK":
                extra = next((s["uids"] for s in structural), [])
                out.append(Finding(
                    "G3_RACE", "LOCK_INVERSION_DEADLOCK", "BLOCK",
                    f"{wf_id}: {v['detail']}; reached after {len(v['trace'])} interleaved steps",
                    key=f"LOCK_INVERSION_DEADLOCK:{wf_id}", witness=[model["uid"]] + actor_uids + v["uids"] + extra,
                    evidence={"trace": v["trace"], "explored_states": result["explored"]},
                    repair={"kind": "order_locks", "order": sorted({s['l1'] for s in structural} | {s['l2'] for s in structural})},
                ))
            elif v["kind"] == "DOUBLE_EFFECT":
                out.append(Finding(
                    "G3_RACE", "DOUBLE_EFFECT", "BLOCK",
                    f"{wf_id}: non-idempotent effect {v['effect']} fires {v['count']} times in one interleaving "
                    f"({len(v['trace'])} steps)",
                    key=f"DOUBLE_EFFECT:{wf_id}:{v['effect']}", witness=[model["uid"]] + actor_uids + v["uids"],
                    context=[u for u in v["uids"] if ":effect:" in u or u.startswith("effect:") or "|effect:" in u],
                    evidence={"trace": v["trace"], "effect": v["effect"], "count": v["count"],
                              "explored_states": result["explored"]},
                    repair={"kind": "idempotency_key", "effect": v["effect"]},
                ))
    return out


# --------------------------------------------------------------- G4 skills

def gate_skills(g: Graph, ctx: GateContext) -> List[Finding]:
    if not ctx.check_skills:
        return []
    out: List[Finding] = []
    for r in g.run(
        """
        MATCH (s:AgentSkill)-[d:DEPENDS_ON_REF]->(t:FP)
        WHERE t.sha <> d.pinned_hash OR (t:MetricDef AND t.is_deprecated = true)
        OPTIONAL MATCH (t)-[:REPLACED_BY]->(r:MetricDef)
        RETURN s.uid AS s, s.file_path AS path, t.uid AS t, d.ref AS ref, d.kind AS kind, d.pinned_hash AS pinned,
               t.sha AS current, coalesce(t.is_deprecated, false) AS deprecated, r.id AS replacement, r.uid AS r
        """):
        reason = "deprecated" if r["deprecated"] else "content changed"
        out.append(Finding(
            "G4_SKILL", "SKILL_STALE", "BLOCK",
            f"{r['path']} depends on {r['kind']} {r['ref']} ({reason}; pinned {r['pinned'][:8]}, now {r['current'][:8]})"
            + (f"; replacement {r['replacement']}" if r["replacement"] else ""),
            key=f"SKILL_STALE:{r['s']}:{r['t']}", witness=[r["s"], r["t"]] + ([r["r"]] if r["r"] else []),
            evidence={"skill": r["path"], "ref": r["ref"], "pinned": r["pinned"], "current": r["current"],
                      "deprecated": r["deprecated"], "replacement": r["replacement"]},
        ))
    for r in g.run(
        """
        MATCH (s:AgentSkill)-[:DEPENDS_ON_MISSING]->(m:MissingRef)
        OPTIONAL MATCH (n:FP {renamed_from: m.ref_uid})
        RETURN s.uid AS s, s.file_path AS path, m.uid AS m, m.ref AS ref, m.kind AS kind, n.uid AS new_uid,
               n.fqn AS new_fqn
        """):
        out.append(Finding(
            "G4_SKILL", "SKILL_BROKEN_REF", "BLOCK",
            f"{r['path']} references {r['kind']} {r['ref']}, which no longer exists"
            + (f" (renamed to {r['new_fqn']})" if r["new_fqn"] else ""),
            key=f"SKILL_BROKEN_REF:{r['s']}:{r['ref']}", witness=[r["s"], r["m"]] + ([r["new_uid"]] if r["new_uid"] else []),
            evidence={"skill": r["path"], "ref": r["ref"], "renamed_to": r["new_fqn"]},
        ))
    return out


# --------------------------------------------------------------- G0 observability

def gate_opaque(g: Graph, ctx: GateContext) -> List[Finding]:
    out: List[Finding] = []
    if ctx.changed_files:
        seen_opaque: Dict[str, dict] = {}
        for r in g.run(
            """
            MATCH pp = SHORTEST 1 (f:Function {rev: $rev})-[:ENTRY_BLOCK|FLOWS_TO|CALLS*0..60]->(b:BasicBlock)-[:HAS_OPAQUE]->(o:OpaqueRegion)
            WHERE f.file_path IN $files
            RETURN f.uid AS f, f.qualname AS fn, b.uid AS b, o.uid AS o, o.opaque_kind AS kind,
                   o.source_span AS span, o.reason AS reason, [x IN nodes(pp) | x.uid] AS trace
            """, {"rev": ctx.rev, "files": ctx.changed_files}):
            seen_opaque.setdefault(r["o"], r)
        for r in seen_opaque.values():
            out.append(Finding(
                "G0_OPAQUE", f"OPAQUE_{r['kind']}", "INCOMPLETE",
                f"{r['fn']} reaches {r['span']}: {r['reason']}",
                key=f"OPAQUE:{r['o']}", witness=list(r["trace"]), evidence={"span": r["span"]},
            ))
        for r in g.run("MATCH (s:SourceFile {rev: $rev}) WHERE s.path IN $files AND s.syntax_error = true RETURN s.uid AS s, s.path AS path",
                       {"rev": ctx.rev, "files": ctx.changed_files}):
            out.append(Finding("G0_OPAQUE", "SYNTAX_ERROR", "INCOMPLETE", f"{r['path']} does not parse; its control flow is unknown",
                               key=f"SYNTAX:{r['s']}", witness=[r["s"]]))
    if ctx.proposal_uid:
        for r in g.run(
            """
            MATCH (q:ProposedQuery {uid: $p})-[:REFERENCES_TABLE]->(t:Table)
            WHERE NOT EXISTS { (t)-[:HAS_STATS]->(:TableStats) }
            RETURN t.uid AS t, t.name AS name, coalesce(t.declared, true) AS declared
            """, {"p": ctx.proposal_uid}):
            out.append(Finding(
                "G0_OPAQUE", "UNPROFILED_TABLE", "INCOMPLETE",
                f"{r['name']} has no data profile" + ("" if r["declared"] else " and is not in the ontology")
                + "; join cardinality, units, and nulls are unknown",
                key=f"UNPROFILED:{r['t']}", witness=[ctx.proposal_uid, r["t"]],
            ))
        for r in g.run(
            "MATCH (q:ProposedQuery {uid: $p})-[:REFERENCES_TABLE]->(t:Table)-[:HAS_TRIGGER|HAS_POLICY]->(x) "
            "WHERE coalesce(x.captured, false) = false RETURN t.name AS name, x.uid AS x", {"p": ctx.proposal_uid}):
            out.append(Finding("G0_OPAQUE", "UNCAPTURED_TRIGGER", "INCOMPLETE",
                               f"{r['name']} has a trigger or row policy whose body was not captured",
                               key=f"TRIGGER:{r['x']}", witness=[ctx.proposal_uid, r["x"]]))
    return out


GATES: List[Callable[[Graph, GateContext], List[Finding]]] = [gate_reality, gate_cfg, gate_race, gate_skills, gate_opaque]
GATE_BY_ID = {"G1_REALITY": gate_reality, "G2_CFG": gate_cfg, "G3_RACE": gate_race, "G4_SKILL": gate_skills,
              "G0_OPAQUE": gate_opaque}


def run_gates(g: Graph, ctx: GateContext, disabled: Optional[set] = None) -> List[Finding]:
    findings: List[Finding] = []
    for gate_id, gate in GATE_BY_ID.items():
        if disabled and gate_id in disabled:
            continue
        findings.extend(gate(g, ctx))
    return findings
