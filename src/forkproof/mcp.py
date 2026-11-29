"""MCP server over stdio, so coding agents check a change before making it.

Speaks MCP revision 2025-06-18 as newline-delimited JSON-RPC 2.0 with no SDK
dependency. Register it in Kiro, Claude Code, Cursor, or any MCP host:

    {"mcpServers": {"forkproof": {"command": "forkproof", "args": ["mcp", "-w", "/path/to/project"]}}}

Every tool verifies inside a fresh ``:memory:`` fork; nothing here writes
to the canonical store.
"""
from __future__ import annotations

import json
import sys
import traceback
from typing import Any, Callable, Dict, List, Optional, TextIO

PROTOCOL = "2025-06-18"

TOOLS: List[Dict[str, Any]] = [
    {"name": "forkproof_schema",
     "description": "Tables, columns, metrics (with units, required filters, deprecations) and workflows of the workspace. Read this before writing SQL.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "forkproof_verify_sql",
     "description": "Verify a SQL query against the real data before using it. Returns SAFE, WARN, INCOMPLETE, or BLOCK with findings, measured impact, and repair hints.",
     "inputSchema": {"type": "object", "properties": {"sql": {"type": "string"},
                                                      "metric": {"type": "string", "description": "metric id the query claims to compute"}},
                     "required": ["sql"], "additionalProperties": False}},
    {"name": "forkproof_fix_sql",
     "description": "Verify a SQL query and apply FORKPROOF's own repair hints until it is SAFE or no automatic fix remains. Returns every round.",
     "inputSchema": {"type": "object", "properties": {"sql": {"type": "string"}, "metric": {"type": "string"}},
                     "required": ["sql"], "additionalProperties": False}},
    {"name": "forkproof_verify_code",
     "description": "Verify new contents for one or more source files (Python or TypeScript) against the current versions: dropped auth guards, swallowed errors, SQL built from input, boundary changes, opaque code.",
     "inputSchema": {"type": "object", "properties": {"files": {"type": "object", "additionalProperties": {"type": "string"},
                                                                "description": "workspace-relative path -> full new file contents"}},
                     "required": ["files"], "additionalProperties": False}},
    {"name": "forkproof_verify_workflow",
     "description": "Model-check a workflow file (all interleavings of its actors) for double effects and deadlocks.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}, "text": {"type": "string"}},
                     "required": ["path", "text"], "additionalProperties": False}},
    {"name": "forkproof_verify_migration",
     "description": "Check a schema migration against agent skills: renamed columns and deprecated metrics they still reference. Includes repaired skill text.",
     "inputSchema": {"type": "object", "properties": {
         "renames": {"type": "object", "additionalProperties": {"type": "string"}},
         "units": {"type": "object", "additionalProperties": {"type": "string"}},
         "deprecate": {"type": "object", "additionalProperties": {"type": ["string", "null"]}}}, "additionalProperties": False}},
    {"name": "forkproof_find_metric",
     "description": "Find the right metric for a description. Vector search, then each hit is checked against the graph for deprecation and conflicting domains.",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}, "k": {"type": "integer", "minimum": 1, "maximum": 20}},
                     "required": ["text"], "additionalProperties": False}},
]


def _verdict_payload(v: Any) -> Dict[str, Any]:
    return {
        "status": v.status,
        "findings": [{"gate": f.gate, "code": f.code, "severity": f.severity, "message": f.message, "repair": f.repair}
                     for f in v.findings],
        "measured_impact": [i.get("text") for i in v.impact],
        "missing_evidence": v.missing_evidence,
        "witness_gram": v.witness.gram if v.witness else None,
        "witness_lossless": v.witness.lossless if v.witness else None,
        "frontier": v.frontier.get("text", ""),
        "skill_repairs": [{"skill": r["skill"], "status": r["status"], "diff": r["diff"]} for r in v.repairs],
        "timings_ms": {k: round(x, 1) for k, x in v.timings_ms.items()},
    }


class Server:
    def __init__(self, workspace: Any):
        self.ws = workspace
        self.handlers: Dict[str, Callable[[Dict[str, Any]], Any]] = {
            "forkproof_schema": self.schema,
            "forkproof_verify_sql": self.verify_sql,
            "forkproof_fix_sql": self.fix_sql,
            "forkproof_verify_code": self.verify_code,
            "forkproof_verify_workflow": self.verify_workflow,
            "forkproof_verify_migration": self.verify_migration,
            "forkproof_find_metric": self.find_metric,
        }

    def schema(self, _: Dict[str, Any]) -> Dict[str, Any]:
        from .agents import schema_brief

        onto = self.ws.spec.get("ontology", {})
        metrics = {m: {k: d.get(k) for k in ("description", "unit", "required_filters", "deprecated", "replaced_by") if d.get(k) is not None}
                   for m, d in (onto.get("metrics") or {}).items()}
        return {"brief": schema_brief(self.ws), "metrics": metrics, "workflows": sorted(self.ws.workflows),
                "skills": sorted(self.ws.skills)}

    def verify_sql(self, a: Dict[str, Any]) -> Dict[str, Any]:
        from .proposals import SqlChange

        return _verdict_payload(self.ws.verify(SqlChange(a["sql"], metric=a.get("metric"), title="MCP SQL")))

    def fix_sql(self, a: Dict[str, Any]) -> Dict[str, Any]:
        from .agents import verify_and_repair
        from .proposals import SqlChange

        steps = verify_and_repair(self.ws, SqlChange(a["sql"], metric=a.get("metric"), title="MCP SQL"))
        return {"final_status": steps[-1].verdict.status, "final_sql": steps[-1].proposal.sql,
                "rounds": [{"round": s.round, "status": s.verdict.status, "sql": s.proposal.sql,
                            "findings": [f.code for f in s.verdict.findings], "changes": s.notes} for s in steps]}

    def verify_code(self, a: Dict[str, Any]) -> Dict[str, Any]:
        from .proposals import CodeChange

        return _verdict_payload(self.ws.verify(CodeChange(dict(a["files"]), title="MCP code change")))

    def verify_workflow(self, a: Dict[str, Any]) -> Dict[str, Any]:
        from .proposals import WorkflowChange

        return _verdict_payload(self.ws.verify(WorkflowChange(a["path"], a["text"], title="MCP workflow change")))

    def verify_migration(self, a: Dict[str, Any]) -> Dict[str, Any]:
        from .proposals import SchemaMigration

        return _verdict_payload(self.ws.verify(SchemaMigration(renames=a.get("renames") or {}, units=a.get("units") or {},
                                                               deprecate=a.get("deprecate") or {}, title="MCP migration")))

    def find_metric(self, a: Dict[str, Any]) -> Dict[str, Any]:
        hits = self.ws.find_metric(a["text"], k=int(a.get("k", 5)))
        return {"hits": [{k: h[k] for k in ("id", "score", "raw_cosine", "verdict", "note", "use")} for h in hits]}

    # ---------------------------------------------------------- JSON-RPC
    def handle(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        method, mid = msg.get("method"), msg.get("id")
        if mid is None:
            return None
        try:
            if method == "initialize":
                result = {"protocolVersion": PROTOCOL, "capabilities": {"tools": {"listChanged": False}},
                          "serverInfo": {"name": "forkproof", "version": _version()},
                          "instructions": "Call forkproof_schema first. Verify every SQL query, code edit, workflow edit, "
                                          "and migration before applying it. Do not apply a BLOCK. Treat INCOMPLETE as not proven."}
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                params = msg.get("params") or {}
                name = params.get("name")
                if name not in self.handlers:
                    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"unknown tool {name}"}}
                try:
                    data = self.handlers[name](params.get("arguments") or {})
                    result = {"content": [{"type": "text", "text": json.dumps(data, default=str)}],
                              "structuredContent": data, "isError": False}
                except Exception as exc:
                    result = {"content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}], "isError": True}
            else:
                return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
            return {"jsonrpc": "2.0", "id": mid, "result": result}
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(exc)}}

    def serve(self, stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout) -> None:
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                stdout.write(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}) + "\n")
                stdout.flush()
                continue
            reply = self.handle(msg)
            if reply is not None:
                stdout.write(json.dumps(reply, default=str) + "\n")
                stdout.flush()


def _version() -> str:
    from . import __version__

    return __version__


def serve(workspace_path: str) -> None:
    from .engine import Workspace

    ws = Workspace(workspace_path)
    print(f"forkproof MCP server ready for {workspace_path}", file=sys.stderr)
    Server(ws).serve()
