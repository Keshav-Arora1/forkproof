"""Thin layer over the Relate Python client.

Every FORKPROOF node carries the base label ``FP`` and a unique ``uid``
string, so snapshots and forks never depend on engine element ids.
Relate rejects map-valued properties, so nested values are stored as JSON
strings.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence

# The ontology procedures are a Relate preview feature; the flag must be set
# before the first connection opens.
os.environ.setdefault("RELATE_PREVIEW", "ontology")

import relate  # noqa: E402

from .schema import SCHEMA_STATEMENTS  # noqa: E402

MAX_ROWS_PER_WRITE = 1000


def _clean_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, (list, tuple)):
        items = list(value)
        if all(isinstance(v, (str, bool, int, float)) for v in items):
            kinds = {type(v) for v in items}
            if len(kinds) <= 1 or kinds <= {int, float}:
                return items
        return json.dumps(items, sort_keys=True, default=str)
    if isinstance(value, dict):
        return json.dumps(value, sort_keys=True, default=str)
    return str(value)


def clean_props(props: Dict[str, Any]) -> Dict[str, Any]:
    out = {}
    for key, value in props.items():
        cleaned = _clean_value(value)
        if cleaned is not None:
            out[key] = cleaned
    return out


# Fields that change when data is (re)profiled, not when meaning changes.
VOLATILE = {"uid", "sha", "embedding", "profiled", "physical_only", "renamed_from"}


def content_sha(props: Dict[str, Any]) -> str:
    body = {k: v for k, v in props.items() if k not in VOLATILE}
    raw = json.dumps(body, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


@dataclass
class Batch:
    """Collects nodes and relationships before one write to the graph."""

    nodes: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    rels: List[Dict[str, Any]] = field(default_factory=list)

    def node(self, uid: str, *labels: str, **props: Any) -> str:
        entry = self.nodes.setdefault(uid, {"uid": uid, "labels": [], "props": {}})
        for label in labels:
            if label not in entry["labels"]:
                entry["labels"].append(label)
        entry["props"].update(props)
        return uid

    def rel(self, src: str, rel_type: str, dst: str, **props: Any) -> None:
        self.rels.append({"s": src, "t": rel_type, "d": dst, "p": props})

    def extend(self, other: "Batch") -> "Batch":
        for uid, entry in other.nodes.items():
            self.node(uid, *entry["labels"], **entry["props"])
        self.rels.extend(other.rels)
        return self


@dataclass
class Snapshot:
    nodes: List[Dict[str, Any]]
    rels: List[Dict[str, Any]]

    @property
    def size(self) -> int:
        return len(self.nodes) + len(self.rels)


def _chunks(rows: Sequence[Any], size: int = MAX_ROWS_PER_WRITE) -> Iterable[Sequence[Any]]:
    for start in range(0, len(rows), size):
        yield rows[start : start + size]


class Graph:
    """One Relate store: a directory, a ``.rl`` file, or ``:memory:``."""

    def __init__(self, path: str = ":memory:", *, apply_schema: bool = True, name: str = "canonical"):
        self.path = path
        self.name = name
        self.conn = relate.connect(path)
        self.query_count = 0
        self.query_ms = 0.0
        # When a list, every query, its parameters, and its rows are appended
        # here. The browser studio replays these on the WASM engine.
        self.trace: Optional[List[Dict[str, Any]]] = None
        if apply_schema:
            for stmt in SCHEMA_STATEMENTS:
                self.conn.execute(stmt)

    def run(self, query: str, params: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        started = time.perf_counter()
        try:
            cursor = self.conn.execute(query, params or {})
            rows = [dict(row) for row in cursor.fetchall()]
            if self.trace is not None:
                self.trace.append({"q": query, "p": dict(params or {}), "rows": rows})
            return rows
        finally:
            self.query_count += 1
            self.query_ms += (time.perf_counter() - started) * 1000

    def write(self, batch: Batch) -> Dict[str, int]:
        node_rows = []
        for entry in batch.nodes.values():
            props = clean_props(entry["props"])
            props["sha"] = content_sha(props)
            node_rows.append({"uid": entry["uid"], "labels": entry["labels"] or ["Entity"], "props": props})
        for chunk in _chunks(node_rows):
            self.run(
                "UNWIND $rows AS r MERGE (n:FP {uid: r.uid}) SET n:$(r.labels) SET n += r.props",
                {"rows": list(chunk)},
            )
        rel_rows = [{"s": r["s"], "t": r["t"], "d": r["d"], "p": clean_props(r["p"])} for r in batch.rels]
        for chunk in _chunks(rel_rows):
            self.run(
                "UNWIND $rows AS r MATCH (a:FP {uid: r.s}), (b:FP {uid: r.d}) "
                "MERGE (a)-[x:$(r.t)]->(b) SET x += r.p",
                {"rows": list(chunk)},
            )
        return {"nodes": len(node_rows), "rels": len(rel_rows)}

    def rehash(self) -> int:
        """Recompute ``sha`` from each node's full property set.

        Several ingest passes write the same node (ontology, then data
        profile), and each pass only sees its own properties."""
        rows = self.run("MATCH (n:FP) RETURN n.uid AS uid, properties(n) AS p")
        updates = [{"uid": r["uid"], "sha": content_sha(r["p"])} for r in rows]
        for chunk in _chunks(updates):
            self.run("UNWIND $rows AS r MATCH (n:FP {uid: r.uid}) SET n.sha = r.sha", {"rows": list(chunk)})
        return len(updates)

    def delete_where(self, label: str, prop: str, value: Any) -> None:
        self.run(f"MATCH (n:`{label}`) WHERE n.`{prop}` = $v DETACH DELETE n", {"v": value})

    def snapshot(self) -> Snapshot:
        nodes = self.run("MATCH (n:FP) RETURN n.uid AS uid, labels(n) AS labels, properties(n) AS props")
        rels = self.run(
            "MATCH (a:FP)-[r]->(b:FP) RETURN a.uid AS s, type(r) AS t, properties(r) AS p, b.uid AS d"
        )
        return Snapshot(nodes=nodes, rels=rels)

    def hydrate(self, snap: Snapshot) -> None:
        for chunk in _chunks(snap.nodes):
            self.run(
                "UNWIND $rows AS r CREATE (n:$(r.labels)) SET n = r.props",
                {"rows": [dict(r) for r in chunk]},
            )
        for chunk in _chunks(snap.rels):
            self.run(
                "UNWIND $rows AS r MATCH (a:FP {uid: r.s}), (b:FP {uid: r.d}) "
                "CREATE (a)-[x:$(r.t)]->(b) SET x = r.p",
                {"rows": [dict(r) for r in chunk]},
            )

    def fork(self, name: str = "fork", snap: Optional[Snapshot] = None) -> "Graph":
        """A disposable ``:memory:`` copy. The source store is never touched."""
        child = Graph(":memory:", name=name)
        child.hydrate(snap or self.snapshot())
        return child

    def counts(self) -> Dict[str, int]:
        rows = self.run(
            "MATCH (n:FP) UNWIND labels(n) AS l WITH l WHERE l <> 'FP' RETURN l AS label, count(*) AS n ORDER BY label"
        )
        out = {r["label"]: r["n"] for r in rows}
        out["_relationships"] = self.run("MATCH (:FP)-[r]->(:FP) RETURN count(r) AS n")[0]["n"]
        return out

    def set_ontology(self, document_yaml: str) -> bool:
        """Store an Ontology Graph Spec document with Relate's native procedure."""
        try:
            self.run("CALL db.ontology.set($o)", {"o": document_yaml})
            return True
        except Exception:
            return False

    def get_ontology(self) -> Optional[str]:
        try:
            rows = self.run("CALL db.ontology.get('json')")
            return rows[0].get("ontology") if rows else None
        except Exception:
            return None

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass

    def __enter__(self) -> "Graph":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()
