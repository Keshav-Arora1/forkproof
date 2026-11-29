"""Bounded model checker for workflow interleavings.

The workflow model is read back from the graph (not from YAML), so a
minimized witness subgraph can be re-checked on its own. Exploration is a
breadth-first search over every interleaving of actor instances; the first
violation of each kind therefore comes with a shortest counterexample.
"""
from __future__ import annotations

from collections import deque
from typing import Any, Dict, List, Optional, Tuple

from .graph import Graph


def load_model(g: Graph, wf_id: str, rev: str = "base") -> Optional[Dict[str, Any]]:
    wf = g.run("MATCH (w:WorkflowSpec {id: $id, rev: $rev}) RETURN w.uid AS uid", {"id": wf_id, "rev": rev})
    if not wf:
        return None
    resources = {}
    import json

    for r in g.run("MATCH (:WorkflowSpec {id: $id, rev: $rev})-[:HAS_RESOURCE]->(r:WorkflowResource) "
                   "RETURN r.name AS name, r.initial AS initial, r.uid AS uid", {"id": wf_id, "rev": rev}):
        init = r["initial"]
        resources[r["name"]] = {"uid": r["uid"], "fields": json.loads(init) if isinstance(init, str) and init.startswith("{") else {}}
    actors = []
    for a in g.run("MATCH (:WorkflowSpec {id: $id, rev: $rev})-[:HAS_ACTOR]->(a:WorkflowActor) "
                   "RETURN a.name AS name, a.instances AS instances, a.uid AS uid ORDER BY a.name", {"id": wf_id, "rev": rev}):
        steps = g.run(
            """
            MATCH (a:WorkflowActor {uid: $a})-[:FIRST_STATE]->(s0)
            MATCH (s0)-[:NEXT_STATE*0..64]->(s:WorkflowState)
            OPTIONAL MATCH (s)-[ee:EMITS_EFFECT]->(e:ExternalEffect)
            OPTIONAL MATCH (s)-[:ACQUIRES_LOCK|RELEASES_LOCK]->(l:ResourceLock)
            RETURN DISTINCT s.uid AS uid, s.idx AS idx, s.op AS op, s.resource AS resource, s.field AS field,
                   s.value AS value, s.skip_if AS skip_if, s.lock AS lock, s.effect AS effect,
                   e.uid AS effect_uid, coalesce(e.idempotent, false) AS idempotent,
                   coalesce(ee.idempotency_key, '') AS key, l.uid AS lock_uid
            ORDER BY idx
            """, {"a": a["uid"]})
        seen, ordered = set(), []
        for s in steps:
            if s["uid"] not in seen:
                seen.add(s["uid"])
                ordered.append(s)
        actors.append({"name": a["name"], "instances": max(1, int(a["instances"] or 1)), "uid": a["uid"], "steps": ordered})
    return {"uid": wf[0]["uid"], "id": wf_id, "resources": resources, "actors": actors}


def explore_workflow(model: Dict[str, Any], max_states: int = 50_000, symmetry: bool = True) -> Dict[str, Any]:
    instances: List[Tuple[str, List[Dict[str, Any]]]] = []
    groups: List[List[int]] = []
    for actor in model["actors"]:
        g = []
        for k in range(actor["instances"]):
            g.append(len(instances))
            instances.append((f"{actor['name']}#{k + 1}", actor["steps"]))
        if len(g) > 1:
            groups.append(g)
    fields = sorted((r, f) for r, d in model["resources"].items() for f in d["fields"])
    field_index = {rf: i for i, rf in enumerate(fields)}
    init_values = tuple(str(model["resources"][r]["fields"][f]) for r, f in fields)
    effects = sorted({s["effect"] for _, steps in instances for s in steps if s["op"] == "effect"})
    effect_index = {e: i for i, e in enumerate(effects)}

    n = len(instances)

    import itertools

    # Symmetry reduction: instances of one actor run identical steps, so a
    # state and any within-group relabelling of its instances are the same
    # behaviour. We fold each state to the lexicographically smallest
    # relabelling. Sound for reachability of a bad state, and verified to give
    # identical verdicts to the unreduced search on every concurrency case.
    group_perms = [[(g, p) for p in itertools.permutations(g)] for g in groups] if (symmetry and groups) else []

    def canon(state):
        if not group_perms:
            return state
        pcs, locks, values, counts, keys = state
        best = None
        for choice in itertools.product(*group_perms):
            rho = {i: i for i in range(n)}
            for g, perm in choice:
                for slot, orig in zip(g, perm):
                    rho[orig] = slot
            npcs = [0] * n
            for i in range(n):
                npcs[rho[i]] = pcs[i]
            nlocks = tuple(sorted((name, rho[owner]) for name, owner in locks))
            cand = (tuple(npcs), nlocks, values, counts, keys)
            if best is None or cand < best:
                best = cand
        return best

    start = canon((tuple([0] * n), tuple(), init_values, tuple([0] * len(effects)), tuple()))
    queue = deque([(start, ())])
    visited = {start}
    violations: Dict[str, Dict[str, Any]] = {}
    explored = 0

    def step(state, i):
        pcs, locks, values, counts, keys = state
        name, steps = instances[i]
        pc = pcs[i]
        if pc >= len(steps):
            return None
        s = steps[pc]
        locks_d = dict(locks)
        values_l = list(values)
        counts_l = list(counts)
        keys_s = set(keys)
        new_pc = pc + 1
        op = s["op"]
        if op == "check":
            idx = field_index.get((s["resource"], s["field"]))
            if idx is not None and s["skip_if"] and values_l[idx] == s["skip_if"]:
                new_pc = len(steps)
        elif op == "write":
            idx = field_index.get((s["resource"], s["field"]))
            if idx is not None:
                values_l[idx] = s["value"]
        elif op == "lock":
            holder = locks_d.get(s["lock"])
            if holder is not None and holder != i:
                return None
            locks_d[s["lock"]] = i
        elif op == "unlock":
            if locks_d.get(s["lock"]) == i:
                del locks_d[s["lock"]]
        elif op == "effect":
            if s["idempotent"]:
                pass
            elif s["key"]:
                k = f"{s['effect']}|{s['key']}"
                if k not in keys_s:
                    keys_s.add(k)
                    counts_l[effect_index[s["effect"]]] += 1
            else:
                counts_l[effect_index[s["effect"]]] += 1
        pcs_l = list(pcs)
        pcs_l[i] = new_pc
        if new_pc >= len(steps):
            locks_d = {k: v for k, v in locks_d.items() if v != i}
        new_state = (tuple(pcs_l), tuple(sorted(locks_d.items())), tuple(values_l), tuple(counts_l), tuple(sorted(keys_s)))
        label = f"{op} {s['effect'] or s['lock'] or (s['resource'] + '.' + s['field'] if s['resource'] else '')}".strip()
        if op == "check" and new_pc == len(steps) and pc + 1 != len(steps):
            label += f" == {s['skip_if']} (skip)"
        return new_state, {"actor": name, "step": s["idx"], "op": label, "uid": s["uid"]}, s

    while queue:
        state, trace = queue.popleft()
        explored += 1
        if explored > max_states:
            return {"status": "BUDGET", "explored": explored, "violations": list(violations.values())}
        moved = False
        for i in range(n):
            res = step(state, i)
            if res is None:
                continue
            moved = True
            new_state, event, s = res
            new_state = canon(new_state)
            new_trace = trace + (event,)
            if s["op"] == "effect" and not s["idempotent"]:
                c = new_state[3][effect_index[s["effect"]]]
                if c > 1 and "DOUBLE_EFFECT" not in violations:
                    uids = sorted({e["uid"] for e in new_trace} | ({s["effect_uid"]} if s["effect_uid"] else set()))
                    uids += [r["uid"] for r in model["resources"].values()]
                    violations["DOUBLE_EFFECT"] = {"kind": "DOUBLE_EFFECT", "effect": s["effect"], "count": c,
                                                   "trace": list(new_trace), "uids": uids}
            if new_state not in visited:
                visited.add(new_state)
                queue.append((new_state, new_trace))
        pcs = state[0]
        done = all(pcs[i] >= len(instances[i][1]) for i in range(n))
        if not moved and not done and "DEADLOCK" not in violations:
            held = dict(state[1])
            waiting = []
            for i in range(n):
                name, steps = instances[i]
                if pcs[i] < len(steps) and steps[pcs[i]]["op"] == "lock":
                    lk = steps[pcs[i]]["lock"]
                    waiting.append(f"{name} waits for {lk} held by {instances[held[lk]][0]}")
            uids = sorted({e["uid"] for e in trace})
            for i in range(n):
                _, steps = instances[i]
                if pcs[i] < len(steps):
                    uids.append(steps[pcs[i]]["uid"])
                    if steps[pcs[i]].get("lock_uid"):
                        uids.append(steps[pcs[i]]["lock_uid"])
            violations["DEADLOCK"] = {"kind": "DEADLOCK", "detail": "; ".join(waiting) or "no actor can proceed",
                                      "trace": list(trace), "uids": sorted(set(uids))}
    return {"status": "DONE", "explored": explored, "violations": list(violations.values())}
