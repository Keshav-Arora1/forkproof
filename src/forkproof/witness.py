"""Minimal witness subgraphs, ``.gram`` rendering, and the causal frontier.

A failing gate returns the node ids it used. The minimizer copies that
subgraph into a fresh ``:memory:`` store, checks the gate still fires there,
then deletes one relationship at a time and keeps every deletion that leaves
the finding intact. The result is 1-minimal: removing any remaining edge
makes the finding disappear.
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .graph import Graph, Snapshot
from .verdict import Finding, Witness

BULKY = {"text", "embedding", "sql_template", "initial"}
KEY_PROPS = {
    "ProposedQuery": ["id"], "MetricDef": ["id", "unit", "is_deprecated"], "Table": ["name"], "Column": ["fqn"],
    "ColumnProfile": ["null_ratio", "p50"], "UnitSignature": ["code"], "JoinRule": ["name", "declared_card"],
    "JoinTelemetry": ["fanout_max", "fanout_avg"], "TableStats": ["row_count", "soft_deleted_rows"],
    "Function": ["qualname", "rev"], "BasicBlock": ["kind", "start_line", "op_summary"], "AuthGuard": ["name"],
    "StateMutation": ["kind", "call"], "ErrorSink": ["swallows_error"], "Sink": ["kind"],
    "OpaqueRegion": ["opaque_kind", "source_span"], "HttpRoute": ["method", "path"],
    "WorkflowSpec": ["id"], "WorkflowActor": ["name", "instances"], "WorkflowState": ["state_name"],
    "ExternalEffect": ["name", "idempotent"], "ResourceLock": ["name"], "WorkflowResource": ["name"],
    "AgentSkill": ["file_path", "status"], "MissingRef": ["ref"], "SourceFile": ["path"],
}


def primary_label(labels: Sequence[str]) -> str:
    rest = [l for l in labels if l != "FP"]
    return rest[0] if rest else "FP"


def subgraph(g: Graph, uids: Iterable[str]) -> Snapshot:
    ids = sorted(set(u for u in uids if u))
    nodes = g.run("MATCH (n:FP) WHERE n.uid IN $ids RETURN n.uid AS uid, labels(n) AS labels, properties(n) AS props", {"ids": ids})
    rels = g.run(
        "MATCH (a:FP)-[r]->(b:FP) WHERE a.uid IN $ids AND b.uid IN $ids "
        "RETURN a.uid AS s, type(r) AS t, properties(r) AS p, b.uid AS d", {"ids": ids})
    return Snapshot(nodes=nodes, rels=rels)


def _reproduces(g: Graph, keys: Set[str], check: Callable[[Graph], List[Finding]]) -> bool:
    found = {f.key for f in check(g)}
    return keys <= found


class _Oracle:
    """Tests whether a chosen set of graph elements still makes the gate fire.

    One element is a node (``("n", uid)``) or an edge (``("e", index)``). The
    gates are monotone: adding elements can only add findings, never remove
    them, which is exactly the precondition QuickXplain needs.
    """

    def __init__(self, snap: Snapshot, keys: Set[str], check: Callable[[Graph], List[Finding]],
                 max_checks: int = 400):
        self.nodes = {n["uid"]: n for n in snap.nodes}
        self.rels = list(snap.rels)
        self.keys = keys
        self.check = check
        self.calls = 0
        self.max_checks = max_checks

    def fires(self, elements: List[Tuple[str, Any]]) -> bool:
        if self.calls >= self.max_checks:
            return False
        self.calls += 1
        keep_rels = [self.rels[e[1]] for e in elements if e[0] == "e"]
        keep_nodes = {e[1] for e in elements if e[0] == "n"}
        for r in keep_rels:  # an edge implies its endpoints
            keep_nodes.add(r["s"])
            keep_nodes.add(r["d"])
        nodes = [self.nodes[u] for u in keep_nodes if u in self.nodes]
        g = Graph(":memory:", name="witness-probe")
        try:
            g.hydrate(Snapshot(nodes=nodes, rels=keep_rels))
            found = {f.key for f in self.check(g)}
            return self.keys <= found
        finally:
            g.close()


def _quickxplain(background: List[Tuple[str, Any]], candidates: List[Tuple[str, Any]],
                 oracle: _Oracle) -> List[Tuple[str, Any]]:
    """Junker's QuickXplain: the minimal subset of ``candidates`` that, with
    ``background``, still makes the gate fire. O(k log(n/k)) oracle calls for a
    minimal core of size k, versus O(n) for a one-at-a-time scan."""
    if oracle.fires(background):
        return []
    if not candidates:
        return []
    if len(candidates) == 1:
        return list(candidates)
    mid = len(candidates) // 2
    c1, c2 = candidates[:mid], candidates[mid:]
    d1 = _quickxplain(background + c1, c2, oracle)
    d2 = _quickxplain(background + d1, c1, oracle)
    return d1 + d2


def minimize(snap: Snapshot, keys: Set[str], check: Callable[[Graph], List[Finding]],
             pinned: Set[str], max_checks: int = 400) -> Tuple[Snapshot, Optional[bool]]:
    """Shrink a witness to a 1-minimal core with QuickXplain.

    This never changes a verdict: the gate already decided before the witness
    was built. It only makes the displayed proof as small as the gate needs.
    """
    if not keys:
        return snap, None
    oracle = _Oracle(snap, keys, check, max_checks=max_checks)
    if not oracle.fires([("n", n["uid"]) for n in snap.nodes] + [("e", i) for i in range(len(snap.rels))]):
        return snap, False

    # Background: pinned edges (and their endpoints) are always kept so the
    # "before" side of a code diff survives. Candidates: everything else.
    pinned_edges = [("e", i) for i, r in enumerate(snap.rels) if r["s"] in pinned and r["d"] in pinned]
    pinned_set = set(pinned_edges)
    edge_cands = [("e", i) for i in range(len(snap.rels)) if ("e", i) not in pinned_set]
    node_cands = [("n", n["uid"]) for n in snap.nodes if n["uid"] not in pinned]
    # Edges first (they pull in endpoints), then any standalone node a gate
    # needs on its own (for example an unprofiled table, proven by absence).
    background = list(pinned_edges) + [("n", u) for u in pinned]
    core_edges = _quickxplain(background, edge_cands, oracle)
    kept_endpoints = {snap.rels[e[1]]["s"] for e in core_edges} | {snap.rels[e[1]]["d"] for e in core_edges} | pinned
    standalone = [n for n in node_cands if n[1] not in kept_endpoints]
    core_nodes_extra = _quickxplain(background + core_edges + [("n", u) for u in kept_endpoints],
                                    standalone, oracle) if standalone else []

    keep_edge_idx = {e[1] for e in core_edges} | {i for i in range(len(snap.rels))
                                                  if ("e", i) in pinned_set}
    kept_rels = [snap.rels[i] for i in sorted(keep_edge_idx)]
    keep_node_uids = ({snap.rels[i]["s"] for i in keep_edge_idx} | {snap.rels[i]["d"] for i in keep_edge_idx}
                      | pinned | {e[1] for e in core_nodes_extra})
    kept_nodes = [n for n in snap.nodes if n["uid"] in keep_node_uids]

    final = Snapshot(nodes=kept_nodes, rels=kept_rels)
    verify = Graph(":memory:", name="lossless-check")
    try:
        verify.hydrate(final)
        lossless = _reproduces(verify, keys, check)
    finally:
        verify.close()
    final.oracle_calls = oracle.calls  # type: ignore[attr-defined]
    return final, lossless


def _fmt(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return f"{value:g}" if isinstance(value, float) else str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_fmt(v) for v in value[:6]) + (", ..." if len(value) > 6 else "") + "]"
    text = str(value).replace("\n", " ")
    if len(text) > 70:
        text = text[:67] + "..."
    return json.dumps(text)


def display_props(labels: Sequence[str], props: Dict[str, Any]) -> Dict[str, Any]:
    keys = KEY_PROPS.get(primary_label(labels), [])
    return {k: props[k] for k in keys if k in props}


def to_gram(snap: Snapshot, title: str = "") -> str:
    var = {}
    lines = []
    if title:
        lines.append(f"// {title}")
    for i, n in enumerate(sorted(snap.nodes, key=lambda n: n["uid"])):
        v = f"n{i}"
        var[n["uid"]] = v
        props = display_props(n["labels"], n["props"])
        body = ", ".join(f"{k}: {_fmt(val)}" for k, val in props.items())
        lines.append(f"({v}:{primary_label(n['labels'])} {{uid: {_fmt(n['uid'])}{', ' + body if body else ''}}})")
    for r in sorted(snap.rels, key=lambda r: (r["s"], r["t"], r["d"])):
        p = {k: v for k, v in (r.get("p") or {}).items() if k not in BULKY}
        body = ", ".join(f"{k}: {_fmt(val)}" for k, val in list(p.items())[:3])
        lines.append(f"({var.get(r['s'], '?')})-[:{r['t']}{' {' + body + '}' if body else ''}]->({var.get(r['d'], '?')})")
    return "\n".join(lines)


def to_witness(snap: Snapshot, title: str, original_edges: int, lossless: Optional[bool]) -> Witness:
    nodes = [{"uid": n["uid"], "label": primary_label(n["labels"]),
              "props": {k: v for k, v in n["props"].items() if k not in BULKY}} for n in snap.nodes]
    rels = [{"s": r["s"], "t": r["t"], "d": r["d"], "p": {k: v for k, v in (r.get("p") or {}).items() if k not in BULKY}}
            for r in snap.rels]
    return Witness(nodes=nodes, rels=rels, gram=to_gram(snap, title), minimized_from=original_edges, lossless=lossless)


_TOKEN = re.compile(r"[A-Za-z0-9_]+|[^\sA-Za-z0-9_]")


def count_tokens(text: str) -> Tuple[int, str]:
    try:
        import tiktoken  # type: ignore

        enc = tiktoken.get_encoding("cl100k_base")
        return len(enc.encode(text)), "tiktoken:cl100k_base"
    except Exception:
        return len(_TOKEN.findall(text)), "regex-proxy"


def frontier_text(witness: Optional[Witness], findings: List[Finding], sources: Dict[str, str]) -> str:
    out = []
    for f in findings:
        out.append(f"[{f.severity}] {f.gate} {f.code}: {f.message}")
        if f.repair:
            out.append(f"  repair hint: {json.dumps(f.repair, default=str)}")
    if witness:
        out.append(f"witness nodes[{len(witness.nodes)}]:")
        for n in witness.nodes:
            props = display_props([n["label"]], n["props"])
            out.append(f"  {n['uid']} :{n['label']} " + " ".join(f"{k}={_fmt(v)}" for k, v in props.items()))
        out.append(f"witness edges[{len(witness.rels)}]:")
        for r in witness.rels:
            out.append(f"  {r['s']} -{r['t']}-> {r['d']}")
        spans: Dict[str, Set[int]] = {}
        for n in witness.nodes:
            fp = n["props"].get("file_path")
            line = n["props"].get("start_line")
            if fp and isinstance(line, int) and fp in sources:
                spans.setdefault(fp, set()).add(line)
        for fp, lines in sorted(spans.items()):
            src = sources[fp].splitlines()
            out.append(f"source {fp}:")
            shown: Set[int] = set()
            for ln in sorted(lines):
                for k in range(max(1, ln - 1), min(len(src), ln + 1) + 1):
                    if k not in shown:
                        shown.add(k)
                        out.append(f"  {k:>4} | {src[k - 1]}")
    return "\n".join(out)
