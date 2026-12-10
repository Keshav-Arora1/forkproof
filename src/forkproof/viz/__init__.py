"""HTML views for notebooks and standalone reports.

Self-contained: inline CSS and JS, no CDN required, so the same output works
in Colab, Kaggle, Jupyter, VS Code, and a plain browser opened from disk.
"""
from __future__ import annotations

import html
import json
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

_HERE = Path(__file__).parent


def _asset(name: str) -> str:
    return (_HERE / name).read_text()


def _layer(label: str) -> str:
    return {
        "OntologyVersion": "A", "Concept": "A", "Table": "A", "Column": "A", "MetricDef": "A", "JoinRule": "A",
        "TableStats": "B", "ColumnProfile": "B", "JoinTelemetry": "B", "UnitSignature": "B",
        "SourceFile": "C", "Function": "C", "BasicBlock": "C", "AuthGuard": "C", "StateMutation": "C",
        "ErrorSink": "C", "Sink": "C", "OpaqueRegion": "C", "HttpRoute": "C",
        "WorkflowSpec": "D", "WorkflowActor": "D", "WorkflowState": "D", "ResourceLock": "D",
        "ExternalEffect": "D", "WorkflowResource": "D",
        "AgentSkill": "E", "MissingRef": "E", "Decision": "E",
        "ProposedQuery": "P",
    }.get(label, "P")


def _short(uid: str) -> str:
    tail = uid.split("|")[-1]
    kind, _, rest = tail.partition(":")
    rest = rest.split("#")[-1] if "#" in rest else rest
    return rest[:38] if rest else kind


def _title(label: str, p: Dict[str, Any], uid: str) -> str:
    rev = " (proposed)" if str(p.get("rev", "")) not in ("", "base") else ""
    if label == "ColumnProfile":
        return f"profile of {p.get('column', _short(uid))}"
    if label == "JoinTelemetry":
        return f"measured {p.get('rule', _short(uid))}: {p.get('fanout_max', '?')}x"
    if label == "TableStats":
        return f"stats of {p.get('table', _short(uid))}"
    if label == "UnitSignature":
        return f"unit {p.get('code', '')}"
    if label == "ProposedQuery":
        return "proposed query"
    if label == "JoinRule":
        return f"join {p.get('name', '')} ({p.get('declared_card', '')})"
    if label == "MetricDef":
        return f"metric {p.get('id', '')}"
    if label == "BasicBlock":
        return f"line {p.get('start_line', '?')}: {str(p.get('op_summary', ''))[:28]}{rev}"
    if label == "Function":
        return f"{p.get('qualname', _short(uid))}{rev}"
    if label == "AuthGuard":
        return f"guard {p.get('name', '')}{rev}"
    if label == "StateMutation":
        return f"{p.get('kind', '')} {p.get('call', '')}{rev}"
    if label == "WorkflowState":
        return f"{p.get('state_name', _short(uid))}{rev}"
    return str(p.get("fqn") or p.get("qualname") or p.get("name") or p.get("id") or p.get("path")
               or p.get("file_path") or _short(uid)) + rev


def graph_payload(nodes: List[Dict[str, Any]], rels: List[Dict[str, Any]], limit: int = 900) -> Dict[str, Any]:
    out_nodes = []
    for n in nodes[:limit]:
        labels = n.get("labels") or [n.get("label", "")]
        label = next((l for l in labels if l != "FP"), "FP")
        props = n.get("props", {})
        title = _title(label, props, n["uid"])
        out_nodes.append({"id": n["uid"], "label": label, "layer": _layer(label), "title": str(title)[:48]})
    keep = {n["id"] for n in out_nodes}
    out_rels = [{"s": r["s"], "d": r["d"], "t": r["t"]} for r in rels if r["s"] in keep and r["d"] in keep]
    return {"nodes": out_nodes, "rels": out_rels}


def verdict_payload(v: Any) -> Dict[str, Any]:
    w = v.witness
    return {
        "title": v.proposal.get("title", v.proposal.get("kind", "")),
        "kind": v.proposal.get("kind", ""),
        "status": v.status,
        "findings": [{"gate": f.gate, "code": f.code, "severity": f.severity, "message": f.message,
                      "witness": list(f.witness)} for f in v.findings],
        "impact": [{"text": i.get("text", ""), "proposed": i.get("proposed"), "canonical": i.get("canonical"),
                    "ratio": i.get("ratio"), "metric": i.get("metric")} for i in v.impact if i.get("ok", True)],
        "witness": {"nodes": [n["uid"] for n in w.nodes], "rels": [[r["s"], r["d"], r["t"]] for r in w.rels],
                    "gram": w.gram, "from": w.minimized_from, "lossless": w.lossless} if w else None,
        "witness_graph": graph_payload([{"uid": n["uid"], "labels": [n["label"]], "props": n["props"]} for n in w.nodes],
                                       w.rels) if w else None,
        "tokens": {"frontier": v.frontier.get("tokens", 0), "raw": v.frontier.get("raw_context_tokens", 0),
                   "tokenizer": v.frontier.get("tokenizer", "")},
        "timings": {k: round(val, 1) for k, val in v.timings_ms.items()},
        "fork": v.fork,
        "repairs": [{"skill": r["skill"], "status": r["status"], "diff": r["diff"]} for r in v.repairs],
        "sql": v.proposal.get("sql", ""),
    }


def _doc(body: str, payload: Dict[str, Any], mode: str, standalone: bool) -> str:
    rid = "fp" + uuid.uuid4().hex[:8]
    data = json.dumps(payload, default=str).replace("</", "<\\/")
    css = _asset("style.css").replace(".fp-root", f"#{rid}")
    js = _asset("app.js")
    inner = (f'<div id="{rid}" class="fp-root" data-mode="{mode}">{body}</div>'
             f'<style>{css}</style>'
             f'<script type="application/json" id="{rid}-data">{data}</script>'
             f'<script>{js}\nFORKPROOF_MOUNT("{rid}");</script>')
    if not standalone:
        return inner
    return ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            "<link rel=\"icon\" href=\"data:,\">"
            "<title>FORKPROOF report</title></head><body style=\"margin:0;background:#111816\">"
            f"{inner}</body></html>")


def verdict_html(v: Any) -> str:
    payload = {"verdicts": [verdict_payload(v)], "graph": None, "stats": None}
    return _doc("", payload, "card", standalone=False)


def report_html(ws: Any, verdicts: List[Any], title: Optional[str] = None, standalone: bool = True) -> str:
    snap = ws.snapshot()
    stats = ws.stats()
    payload = {
        "title": title or (ws.spec.get("ontology", {}).get("name") or "workspace"),
        "graph": graph_payload(snap.nodes, snap.rels),
        "verdicts": [verdict_payload(v) for v in verdicts],
        "stats": {"counts": stats["counts"], "load_ms": stats["load_ms"], "tables": stats["tables"],
                  "native_ontology": stats["native_ontology"], "raw_tokens": stats["raw_context_tokens"]},
    }
    return _doc("", payload, "report", standalone)


def save_report(ws: Any, verdicts: List[Any], path: str = "forkproof_report.html", title: Optional[str] = None) -> str:
    Path(path).write_text(report_html(ws, verdicts, title=title, standalone=True))
    return path


def show(obj: Any, ws: Any = None) -> None:
    """Display a verdict, a list of verdicts, or a report inside a notebook."""
    from IPython.display import HTML, display  # type: ignore

    if isinstance(obj, list):
        display(HTML(report_html(ws, obj, standalone=False)))
    else:
        display(HTML(verdict_html(obj)))


def escape(text: str) -> str:
    return html.escape(text)
