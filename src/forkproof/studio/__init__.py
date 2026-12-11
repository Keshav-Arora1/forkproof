"""Zero-install browser studio on ``@relate/relate-wasm``.

``export_studio`` writes one HTML file. Opened in a browser, it:

* loads the canonical graph into Relate compiled to WebAssembly, persisted in
  OPFS from a dedicated worker (falls back to ``:memory:`` where OPFS is
  unavailable);
* re-creates every proposal's fork in the browser (canonical copy plus the
  proposal's delta) and replays every gate query the native engine ran,
  comparing rows: identical rows mean the browser reaches the same verdict;
* model-checks workflow YAML you edit, entirely in the page;
* runs your own Cypher against a scratch fork.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..gates import GateContext, run_gates
from ..graph import Snapshot
from ..schema import SCHEMA_STATEMENTS
from ..viz import _doc, report_html, verdict_payload, graph_payload

_HERE = Path(__file__).parent
RELATE_WASM_VERSION = "1.4.0"
BULKY = {"text"}


def _strip(props: Dict[str, Any], keep_embedding: bool) -> Dict[str, Any]:
    out = {k: v for k, v in props.items() if k not in BULKY}
    if not keep_embedding:
        out.pop("embedding", None)
    return out


def float_keys(props: Dict[str, Any]) -> List[str]:
    """Keys holding floats. JSON drops the difference between 5 and 5.0, and
    Relate's property-type constraints care, so the browser re-adds it."""
    out = []
    for k, v in (props or {}).items():
        if isinstance(v, float) and not isinstance(v, bool):
            out.append(k)
        elif isinstance(v, list) and v and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in v) \
                and any(isinstance(x, float) for x in v):
            out.append(k)
    return out


def _node_row(n: Dict[str, Any]) -> Dict[str, Any]:
    props = _strip(n["props"], "MetricDef" in n["labels"])
    return {"labels": n["labels"], "props": props, "f": float_keys(props)}


def _rel_row(r: Dict[str, Any]) -> Dict[str, Any]:
    p = r.get("p") or {}
    return {"s": r["s"], "t": r["t"], "d": r["d"], "p": p, "f": float_keys(p)}


def _node_rows(snap: Snapshot) -> List[Dict[str, Any]]:
    return [_node_row(n) for n in snap.nodes]


def _rel_key(r: Dict[str, Any]) -> str:
    return json.dumps([r["s"], r["t"], r["d"], r.get("p") or {}], sort_keys=True, default=str)


def fork_delta(base: Snapshot, forked: Snapshot) -> Dict[str, Any]:
    """What the proposal changed in its fork, in replayable form."""
    b_nodes = {n["uid"]: n for n in base.nodes}
    f_nodes = {n["uid"]: n for n in forked.nodes}
    removed = sorted(set(b_nodes) - set(f_nodes))
    upserts = []
    for uid, n in f_nodes.items():
        old = b_nodes.get(uid)
        if old is None or old["props"] != n["props"] or sorted(old["labels"]) != sorted(n["labels"]):
            upserts.append(_node_row(n))
    b_rels = Counter(_rel_key(r) for r in base.rels)
    f_rels = Counter(_rel_key(r) for r in forked.rels)
    removed_set = set(removed)
    add_rels, del_rels = [], []
    for key, count in (f_rels - b_rels).items():
        s, t, d, p = json.loads(key)
        add_rels += [_rel_row({"s": s, "t": t, "d": d, "p": p})] * count
    for key, count in (b_rels - f_rels).items():
        s, t, d, p = json.loads(key)
        if s in removed_set or d in removed_set:
            continue
        del_rels += [_rel_row({"s": s, "t": t, "d": d, "p": p})] * count
    return {"remove_nodes": removed, "upsert_nodes": upserts, "add_rels": add_rels, "remove_rels": del_rels}


def trace_proposal(ws: Any, proposal: Any) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    snap = ws.snapshot()
    fork = ws.graph.fork("studio-trace", snap)
    try:
        ctx = GateContext()
        ws._apply(fork, proposal, ctx, {})
        delta = fork_delta(snap, fork.snapshot())
        fork.trace = []
        run_gates(fork, ctx, ws.disabled_gates)
        trace = [{"q": t["q"], "p": t["p"], "pf": float_keys(t["p"]), "rows": t["rows"]} for t in fork.trace]
        return delta, trace
    finally:
        fork.close()


def export_studio(ws: Any, proposals: List[Any], path: str = "site/index.html", title: Optional[str] = None,
                  store_name: Optional[str] = None) -> str:
    verdicts = [ws.verify(p) for p in proposals]
    snap = ws.snapshot()
    canonical = {"nodes": _node_rows(snap), "rels": [_rel_row(r) for r in snap.rels]}
    forks = []
    for p in proposals:
        delta, trace = trace_proposal(ws, p)
        forks.append({"delta": delta, "trace": trace})
    wf_examples = {path_: text for path_, (_, text) in ws.workflows.items()}
    from ..demo import INVOICE_CAPTURE_FAST_YAML, LEDGER_SYNC_INVERTED_YAML

    name = store_name or ("forkproof-" + "".join(c if c.isalnum() else "-" for c in (ws.spec.get("ontology", {}).get("id") or "workspace"))[:40])
    stats = ws.stats()
    raw_name = ws.spec.get("ontology", {}).get("name") or "workspace"
    display_title = title or f"Sandbox Workspace: {raw_name.replace(' domain model', '')} (Sample Repo: SQL · Code · Workflows · Skills)"
    payload = {
        "title": display_title,
        "graph": graph_payload(snap.nodes, snap.rels),
        "verdicts": [verdict_payload(v) for v in verdicts],
        "stats": {"counts": stats["counts"], "load_ms": stats["load_ms"], "tables": stats["tables"],
                  "native_ontology": stats["native_ontology"], "raw_tokens": stats["raw_context_tokens"]},
        "studio": {
            "relate_wasm": RELATE_WASM_VERSION,
            "store": name,
            "canonical": canonical,
            "canonical_sha": hashlib.sha256(json.dumps(canonical, sort_keys=True, default=str).encode()).hexdigest()[:16],
            "schema": SCHEMA_STATEMENTS,
            "forks": forks,
            "workflows": wf_examples,
            "workflow_examples": {"invoice_capture without lock or key": INVOICE_CAPTURE_FAST_YAML,
                                  "ledger_sync with inverted locks": LEDGER_SYNC_INVERTED_YAML},
        },
    }
    html = _doc("", payload, "report", standalone=True)
    extra_css = (_HERE / "studio.css").read_text()
    studio_js = (_HERE / "studio.js").read_text()
    html = html.replace("<title>FORKPROOF report</title>", "<title>FORKPROOF studio</title>")
    marker = "</body></html>"
    # The studio script runs before the report mounts, so FORKPROOF_EXTEND is
    # defined when the first proposal is shown.
    rid_start = html.index('<div id="') + 9
    rid = html[rid_start:html.index('"', rid_start)]
    html = html.replace(f'FORKPROOF_MOUNT("{rid}");', "")
    html = html.replace(marker, f"<style>{extra_css.replace('.fp-root', '#' + rid)}</style>"
                                f"<script type=\"module\">{studio_js}\nwindow.FORKPROOF_STUDIO_BOOT(\"{rid}\");</script>{marker}")
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html)
    return str(out)
