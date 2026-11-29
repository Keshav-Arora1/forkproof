"""The workspace: one canonical Relate store, many disposable forks.

    ws = Workspace("path/to/workspace")
    verdict = ws.verify(SqlChange("SELECT ...", metric="net_revenue"))
    if verdict.status in ("SAFE", "WARN"):
        ws.commit(proposal)

``verify`` never writes to the canonical store. It snapshots it, hydrates a
``:memory:`` fork, applies the proposal there, runs the gates, minimizes the
witness, and disposes of the fork.
"""
from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import duckdb
import yaml

from .embed import embed, relate_score_to_raw_cosine
from .gates import GateContext, run_gates
from .graph import Batch, Graph, Snapshot, clean_props, content_sha
from .ingest.code import DEFAULT_POLICY, code_batch
from .ingest.ontology import ontology_batch, to_ogs_yaml
from .ingest.reality import connect_data_dir, profile_tables
from .ingest.skills import extract_refs, ref_uids, repair_skill, skill_batch
from .ingest.ontology import split_filter
from .ingest.sql import SqlContext, analyze_sql, filter_leak_sql, proposal_batch, proposal_id_for
from .ingest.workflow import workflow_batch
from .proposals import CodeChange, Composite, SchemaMigration, SkillChange, SqlChange, WorkflowChange
from .verdict import ORDER, Finding, Verdict
from .witness import count_tokens, frontier_text, minimize, subgraph, to_witness

CODE_SUFFIXES = {".py", ".ts", ".tsx", ".js", ".mjs"}


class Workspace:
    def __init__(self, root: str | Path, store: str = ":memory:", pin_file: Optional[str] = None,
                 profile_data: bool = True, disabled_gates: Optional[Set[str]] = None):
        """``profile_data=False`` and ``disabled_gates`` exist for ablation studies."""
        self.root = Path(root)
        self.profile_data = profile_data
        self.disabled_gates = set(disabled_gates or ())
        spec_path = self.root / "forkproof.yaml"
        self.spec: Dict[str, Any] = yaml.safe_load(spec_path.read_text()) if spec_path.exists() else {"ontology": {}}
        self.policy = {**DEFAULT_POLICY, **(self.spec.get("code") or {})}
        self.graph = Graph(store, name="canonical")
        self.sources: Dict[str, str] = {}
        self.skills: Dict[str, str] = {}
        self.workflows: Dict[str, Tuple[Dict[str, Any], str]] = {}
        self.pins: Dict[str, Dict[str, str]] = {}
        self.pin_file = Path(pin_file) if pin_file else self.root / ".forkproof" / "pins.json"
        self.coverage: Dict[str, Any] = {}
        self.decisions: List[Dict[str, Any]] = []
        self._snap: Optional[Snapshot] = None
        self.duck: Optional[duckdb.DuckDBPyConnection] = None
        self._duck_lock = threading.Lock()
        self.tables: List[str] = []
        self.load_ms: Dict[str, float] = {}
        self.raw_context_tokens = 0
        self.tokenizer = ""
        self.load()

    # ------------------------------------------------------------------ load
    def _timed(self, name: str, fn, *args):
        t = time.perf_counter()
        out = fn(*args)
        self.load_ms[name] = (time.perf_counter() - t) * 1000
        return out

    def load(self) -> None:
        self._timed("ontology", self._load_ontology)
        self._timed("reality", self._load_reality)
        self._timed("code", self._load_code)
        self._timed("workflows", self._load_workflows)
        self._timed("hash", self.graph.rehash)
        self._timed("skills", self._load_skills)
        self._snap = None
        self.raw_context_tokens, self.tokenizer = count_tokens(self.raw_context())

    def _load_ontology(self) -> None:
        self.graph.write(ontology_batch(self.spec))
        self.ogs_yaml = to_ogs_yaml(self.spec)
        self.native_ontology = self.graph.set_ontology(self.ogs_yaml)

    def _load_reality(self) -> None:
        data_dir = self.root / "data"
        self.duck = duckdb.connect()
        if data_dir.exists() and self.profile_data:
            self.duck, self.tables = connect_data_dir(data_dir, self.duck)
            self.graph.write(profile_tables(self.duck, self.tables, self.spec))
        elif not self.profile_data:
            self.duck = None

    def _load_code(self) -> None:
        src_dir = self.root / "src"
        files = {}
        if src_dir.exists():
            for p in sorted(src_dir.rglob("*")):
                if p.suffix in CODE_SUFFIXES and p.is_file():
                    files[str(p.relative_to(self.root))] = p.read_text()
        self.sources = files
        if files:
            batch, cov = code_batch(files, self.policy, rev="base")
            self.graph.write(batch)
            self.coverage["code"] = cov

    def _load_workflows(self) -> None:
        wf_dir = self.root / "workflows"
        if not wf_dir.exists():
            return
        for p in sorted(wf_dir.glob("*.y*ml")):
            text = p.read_text()
            spec = yaml.safe_load(text)
            rel = str(p.relative_to(self.root))
            self.workflows[rel] = (spec, text)
            self.graph.write(workflow_batch(spec, rel, rev="base"))

    def _load_skills(self) -> None:
        for p in sorted(self.root.rglob("*.md")):
            if p.name in {"SKILL.md", "AGENTS.md"} or "skills" in p.parts:
                rel = str(p.relative_to(self.root))
                if rel.startswith(".forkproof"):
                    continue
                self.skills[rel] = p.read_text()
        if self.pin_file.exists():
            self.pins = json.loads(self.pin_file.read_text())
        self._link_skills(self.graph, self.skills)
        if not self.pin_file.exists():
            self.pin_skills()

    # ---------------------------------------------------------------- skills
    def _known(self, g: Graph) -> Tuple[Dict[str, Set[str]], Dict[str, str]]:
        tables = {r["n"] for r in g.run("MATCH (t:Table) RETURN t.name AS n")}
        metrics = {r["n"] for r in g.run("MATCH (m:MetricDef) RETURN m.id AS n")}
        fns = {r["s"]: r["u"] for r in g.run("MATCH (f:Function {rev: 'base'}) RETURN f.symbol AS s, f.uid AS u")}
        return {"tables": tables, "metrics": metrics, "functions": set(fns)}, fns

    def _link_skills(self, g: Graph, skills: Dict[str, str]) -> None:
        known, fn_uids = self._known(g)
        for path, text in skills.items():
            g.run("MATCH (s:AgentSkill {file_path: $p}) OPTIONAL MATCH (s)-[:DEPENDS_ON_MISSING]->(m:MissingRef) "
                  "DETACH DELETE s, m", {"p": path})
            refs = extract_refs(text, known)
            links = ref_uids(refs, fn_uids)
            pins = self.pins.get(path, {})
            uids = [u for u, _, _ in links] + list(pins)
            existing = {r["uid"]: r["sha"] for r in g.run(
                "MATCH (n:FP) WHERE n.uid IN $ids RETURN n.uid AS uid, n.sha AS sha", {"ids": uids})}
            g.write(skill_batch(path, text, links, existing, pins, list(pins)))

    def pin_skills(self) -> Dict[str, Dict[str, str]]:
        """Record the current content hash of every skill dependency."""
        pins: Dict[str, Dict[str, str]] = {}
        for r in self.graph.run("MATCH (s:AgentSkill)-[:DEPENDS_ON_REF]->(t:FP) RETURN s.file_path AS p, t.uid AS u, t.sha AS sha"):
            pins.setdefault(r["p"], {})[r["u"]] = r["sha"]
        self.pins = pins
        self.graph.run("MATCH (s:AgentSkill)-[d:DEPENDS_ON_REF]->(t:FP) SET d.pinned_hash = t.sha")
        try:
            self.pin_file.parent.mkdir(parents=True, exist_ok=True)
            self.pin_file.write_text(json.dumps(pins, indent=2, sort_keys=True))
        except OSError:
            pass
        self._snap = None
        return pins

    # ------------------------------------------------------------- utilities
    def raw_context(self) -> str:
        """What a naive agent would paste into its prompt: every file plus table samples."""
        parts = [yaml.safe_dump(self.spec, sort_keys=False)]
        parts += [f"# {p}\n{t}" for p, t in sorted(self.sources.items())]
        parts += [f"# {p}\n{t}" for p, (_, t) in sorted(self.workflows.items())]
        parts += [f"# {p}\n{t}" for p, t in sorted(self.skills.items())]
        if self.duck is not None:
            for t in self.tables:
                try:
                    df = self.duck.execute(f'SELECT * FROM "{t}" LIMIT 20').fetchall()
                    cols = [d[0] for d in self.duck.description]
                    parts.append(f"# table {t}\n" + ",".join(cols) + "\n" + "\n".join(",".join(map(str, r)) for r in df))
                except Exception:
                    pass
        return "\n\n".join(parts)

    def snapshot(self) -> Snapshot:
        if self._snap is None:
            self._snap = self.graph.snapshot()
        return self._snap

    def sql_context(self, g: Graph) -> SqlContext:
        cols: Dict[str, Set[str]] = {}
        for r in g.run("MATCH (t:Table)-[:HAS_COLUMN]->(c:Column) RETURN t.name AS t, c.name AS c"):
            cols.setdefault(r["t"], set()).add(r["c"])
        for r in g.run("MATCH (t:Table) RETURN t.name AS t"):
            cols.setdefault(r["t"], set())
        joins = g.run("MATCH (j:JoinRule) RETURN j.name AS name, j.left_table AS left_table, j.left_column AS left_column, "
                      "j.right_table AS right_table, j.right_column AS right_column")
        return SqlContext(cols, joins)

    def query(self, cypher: str, **params: Any) -> List[Dict[str, Any]]:
        return self.graph.run(cypher, params)

    def stats(self) -> Dict[str, Any]:
        return {"counts": self.graph.counts(), "load_ms": {k: round(v, 1) for k, v in self.load_ms.items()},
                "native_ontology": getattr(self, "native_ontology", False), "tables": self.tables,
                "raw_context_tokens": self.raw_context_tokens, "tokenizer": self.tokenizer,
                "coverage": self.coverage}

    # ------------------------------------------------------------- apply
    def _apply(self, g: Graph, proposal: Any, ctx: GateContext, notes: Dict[str, Any]) -> None:
        if isinstance(proposal, Composite):
            for part in proposal.parts:
                self._apply(g, part, ctx, notes)
            return
        if isinstance(proposal, SqlChange):
            pid = proposal_id_for(proposal.sql)
            try:
                analysis = analyze_sql(proposal.sql, self.sql_context(g))
            except Exception as exc:
                b = Batch()
                b.node(f"proposal:{pid}", "ProposedQuery", id=pid, sql=proposal.sql, parse_error=str(exc)[:300])
                g.write(b)
                ctx.proposal_uid = f"proposal:{pid}"
                notes["parse_error"] = str(exc)[:300]
                return
            known_metrics = {r["n"] for r in g.run("MATCH (m:MetricDef) RETURN m.id AS n")}
            g.write(proposal_batch(analysis, pid, proposal.metric, known_metrics))
            ctx.proposal_uid = f"proposal:{pid}"
            notes["sql_analysis"] = analysis
            notes["filter_evidence"] = self._filter_evidence(g, proposal, analysis, ctx.proposal_uid, known_metrics)
            return
        if isinstance(proposal, CodeChange):
            external = {r["s"]: r["u"] for r in g.run(
                "MATCH (f:Function {rev: 'base'}) WHERE NOT f.file_path IN $files RETURN f.symbol AS s, f.uid AS u",
                {"files": list(proposal.files)})}
            batch, cov = code_batch(proposal.files, self.policy, rev=ctx.rev, external_functions=external)
            g.write(batch)
            ctx.changed_files = sorted(set(ctx.changed_files) | set(proposal.files))
            notes["code_coverage"] = cov
            return
        if isinstance(proposal, WorkflowChange):
            spec = yaml.safe_load(proposal.text)
            g.write(workflow_batch(spec, proposal.path, rev=ctx.rev))
            ctx.workflows = sorted(set(ctx.workflows) | {spec["id"]})
            return
        if isinstance(proposal, SchemaMigration):
            self._apply_migration(g, proposal)
            self._link_skills(g, self.skills)
            ctx.check_skills = True
            notes["migration"] = proposal.describe()
            return
        if isinstance(proposal, SkillChange):
            saved = self.pins.get(proposal.path)
            self.pins.pop(proposal.path, None)
            try:
                self._link_skills(g, {proposal.path: proposal.text})
            finally:
                if saved is not None:
                    self.pins[proposal.path] = saved
            ctx.check_skills = True
            return
        raise TypeError(f"unsupported proposal: {type(proposal).__name__}")

    def _filter_evidence(self, g: Graph, proposal: SqlChange, analysis: Dict[str, Any], p_uid: str,
                         known_metrics: Set[str]) -> List[Dict[str, Any]]:
        """Run each required metric filter against the data: how many excluded rows does this query let in?"""
        if self.duck is None:
            return []
        metrics = {proposal.metric} if proposal.metric else set()
        metrics |= {o for o in analysis["outputs"] if o in known_metrics}
        mdefs = self.spec.get("ontology", {}).get("metrics") or {}
        out = []
        batch = Batch()
        for m in sorted(x for x in metrics if x):
            for pred in (mdefs.get(m) or {}).get("required_filters") or []:
                col, _ = split_filter(pred)
                table = col.split(".")[0]
                if table not in analysis["tables"] or table not in self.tables:
                    continue
                q = filter_leak_sql(proposal.sql, table, pred)
                if not q:
                    continue
                try:
                    with self._duck_lock:
                        leaked, passing = self.duck.execute(q).fetchone()
                except Exception as exc:
                    out.append({"metric": m, "predicate": pred, "error": str(exc)})
                    continue
                batch.rel(p_uid, "FILTER_EVIDENCE", f"col:{col}", predicate=pred, leaked_rows=int(leaked),
                          passing_rows=int(passing), method="duckdb")
                out.append({"metric": m, "predicate": pred, "leaked_rows": int(leaked), "passing_rows": int(passing)})
        if batch.rels:
            g.write(batch)
        return out

    def _apply_migration(self, g: Graph, m: SchemaMigration) -> None:
        for old, new in m.renames.items():
            if "." in old:
                old_uid, new_uid = f"col:{old}", f"col:{new}"
                table, col = new.split(".")
                g.run("MATCH (c:Column {uid: $o}) SET c.uid = $n, c.name = $col, c.fqn = $fqn, c.table = $t, c.renamed_from = $o",
                      {"o": old_uid, "n": new_uid, "col": col, "fqn": new, "t": table})
            else:
                g.run("MATCH (t:Table {uid: $o}) SET t.uid = $n, t.name = $name, t.fqn = $name, t.renamed_from = $o",
                      {"o": f"table:{old}", "n": f"table:{new}", "name": new})
        for col, unit in m.units.items():
            g.run("MATCH (c:Column {uid: $u}) SET c.declared_unit = $unit", {"u": f"col:{col}", "unit": unit})
        for metric, replacement in m.deprecate.items():
            g.run("MATCH (x:MetricDef {uid: $u}) SET x.is_deprecated = true", {"u": f"metric:{metric}"})
            if replacement:
                g.run("MATCH (x:MetricDef {uid: $u}), (y:MetricDef {uid: $r}) MERGE (x)-[:REPLACED_BY]->(y)",
                      {"u": f"metric:{metric}", "r": f"metric:{replacement}"})
        touched = [f"col:{n}" for n in m.renames.values() if "." in n] + [f"table:{n}" for n in m.renames.values() if "." not in n]
        touched += [f"col:{c}" for c in m.units] + [f"metric:{x}" for x in m.deprecate]
        for r in g.run("MATCH (n:FP) WHERE n.uid IN $ids RETURN n.uid AS uid, properties(n) AS p", {"ids": touched}):
            g.run("MATCH (n:FP {uid: $u}) SET n.sha = $sha", {"u": r["uid"], "sha": content_sha(r["p"])})

    # ------------------------------------------------------------- verify
    def verify(self, proposal: Any, minimize_witness: bool = True, rev: str = "proposed") -> Verdict:
        t0 = time.perf_counter()
        snap = self.snapshot()
        fork = self.graph.fork("fork", snap)
        t_fork = time.perf_counter()
        ctx = GateContext(rev=rev)
        notes: Dict[str, Any] = {}
        try:
            self._apply(fork, proposal, ctx, notes)
            t_apply = time.perf_counter()
            findings = run_gates(fork, ctx, self.disabled_gates)
            findings.sort(key=lambda f: (-ORDER[f.severity], f.gate, f.code))
            t_gates = time.perf_counter()
            status = Verdict.status_of(findings)
            witness = None
            if findings:
                top = [f for f in findings if f.severity == status]
                uids = {u for f in top for u in f.witness} | {u for f in top for u in f.context}
                pinned = {u for f in top for u in f.context}
                snap_w = subgraph(fork, uids)
                original_edges = len(snap_w.rels)
                lossless = None
                if minimize_witness and status in {"BLOCK", "INCOMPLETE", "WARN"}:
                    keys = {f.key for f in top}
                    snap_w, lossless = minimize(snap_w, keys, lambda mg: run_gates(mg, ctx, self.disabled_gates), pinned)
                title = f"FORKPROOF witness: {status} " + ", ".join(sorted({f.code for f in top}))
                witness = to_witness(snap_w, title, original_edges, lossless)
            t_witness = time.perf_counter()
            impact = self._impact(proposal, findings, notes) if isinstance(proposal, SqlChange) else []
            repairs = self._skill_repairs(fork, findings) if any(f.gate == "G4_SKILL" for f in findings) else []
            ftext = frontier_text(witness, findings, self.sources)
            ftokens, _ = count_tokens(ftext)
            counts = fork.counts()
            verdict = Verdict(
                proposal=proposal.describe(),
                status=status,
                findings=findings,
                witness=witness,
                frontier={"text": ftext, "tokens": ftokens, "raw_context_tokens": self.raw_context_tokens,
                          "tokenizer": self.tokenizer},
                timings_ms={"fork": (t_fork - t0) * 1000, "apply": (t_apply - t_fork) * 1000,
                            "gates": (t_gates - t_apply) * 1000, "witness": (t_witness - t_gates) * 1000,
                            "total": (time.perf_counter() - t0) * 1000},
                fork={"nodes": sum(v for k, v in counts.items() if not k.startswith("_")),
                      "relationships": counts.get("_relationships", 0), "store": ":memory:",
                      "canonical_unchanged": True, "queries": fork.query_count},
                impact=impact,
                missing_evidence=[f.message for f in findings if f.severity == "INCOMPLETE"],
                repairs=repairs,
            )
            verdict.notes = notes  # type: ignore[attr-defined]
            return verdict
        finally:
            fork.close()

    def verify_many(self, proposals: Iterable[Any], workers: int = 1) -> List[Verdict]:
        items = list(proposals)
        if workers <= 1:
            return [self.verify(p) for p in items]
        self.snapshot()
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(self.verify, items))

    # ------------------------------------------------------------- impact
    def _scalar(self, sql: str, prefer: Optional[str]) -> Optional[float]:
        if self.duck is None:
            return None
        with self._duck_lock:
            rows = self.duck.execute(f"SELECT * FROM ({sql.rstrip().rstrip(';')}) AS fp_q LIMIT 100000").fetchall()
            cols = [d[0] for d in self.duck.description]
        if not rows:
            return 0.0
        idx = cols.index(prefer) if prefer in cols else next(
            (i for i in range(len(cols) - 1, -1, -1) if isinstance(rows[0][i], (int, float))), None)
        if idx is None:
            return None
        return float(sum(r[idx] or 0 for r in rows))

    def _impact(self, proposal: SqlChange, findings: List[Finding], notes: Dict[str, Any]) -> List[Dict[str, Any]]:
        if any(f.code == "UNPROFILED_TABLE" for f in findings) or self.duck is None:
            return []
        metric = proposal.metric or next((o for o in notes.get("sql_analysis", {}).get("outputs", [])
                                          if o in (self.spec.get("ontology", {}).get("metrics") or {})), None)
        mdef = (self.spec.get("ontology", {}).get("metrics") or {}).get(metric or "", {}) or {}
        if mdef.get("deprecated") and mdef.get("replaced_by"):
            canonical_name = mdef["replaced_by"]
            mdef = (self.spec["ontology"]["metrics"].get(canonical_name) or {})
        else:
            canonical_name = metric
        template = mdef.get("sql")
        if not template:
            return []
        try:
            got = self._scalar(proposal.sql, metric)
            want = self._scalar(template, canonical_name)
        except Exception as exc:
            return [{"text": f"counterfactual run failed: {exc}", "ok": False}]
        if got is None or want is None:
            return []
        ratio = (got / want) if want else None
        text = (f"proposed query returns {got:,.2f}; canonical {canonical_name} returns {want:,.2f}"
                + (f" ({ratio:.2f}x)" if ratio is not None else ""))
        return [{"text": text, "proposed": got, "canonical": want, "ratio": ratio, "metric": canonical_name, "ok": True}]

    # ------------------------------------------------------------- repairs
    def _skill_repairs(self, fork: Graph, findings: List[Finding]) -> List[Dict[str, Any]]:
        renames = {r["old"].split(":", 1)[1]: r["new"].split(":", 1)[1] for r in fork.run(
            "MATCH (n:FP) WHERE n.renamed_from IS NOT NULL RETURN n.renamed_from AS old, n.uid AS new")}
        units = {}
        for old, new in renames.items():
            if "." not in old:
                continue
            rows = fork.run("MATCH (c:Column {uid: $u}) RETURN c.declared_unit AS unit", {"u": f"col:{new}"})
            new_unit = rows[0]["unit"] if rows else ""
            old_unit = (((self.spec.get("ontology", {}).get("tables") or {}).get(old.split(".")[0]) or {}).get("columns") or {}).get(old.split(".")[1], {}) or {}
            if old_unit.get("unit") == "dollars" and new_unit == "cents":
                units[old] = 100.0
        metric_repl = {r["old"]: r["new"] for r in fork.run(
            "MATCH (a:MetricDef)-[:REPLACED_BY]->(b:MetricDef) WHERE a.is_deprecated = true RETURN a.id AS old, b.id AS new")}
        repairs = []
        stale_paths = sorted({f.evidence.get("skill") for f in findings if f.gate == "G4_SKILL" and f.evidence.get("skill")})
        for path in stale_paths:
            text = self.skills.get(path, "")
            new_text, diff = repair_skill(text, renames, units, metric_repl)
            check = self._recheck_skill(fork, path, new_text)
            repairs.append({"skill": path, "diff": diff, "new_text": new_text,
                            "status": "REPAIRED" if check == 0 and diff else ("FAILED_REPAIR" if diff else "NO_AUTOMATIC_FIX"),
                            "remaining_findings": check})
        return repairs

    def _recheck_skill(self, fork: Graph, path: str, text: str) -> int:
        probe = fork.fork("skill-recheck")
        try:
            saved = self.pins.pop(path, None)
            try:
                self._link_skills(probe, {path: text})
            finally:
                if saved is not None:
                    self.pins[path] = saved
            from .gates import gate_skills

            return len([f for f in gate_skills(probe, GateContext(check_skills=True)) if f.evidence.get("skill") == path])
        finally:
            probe.close()

    # ------------------------------------------------------------- commit
    def commit(self, proposal: Any, verdict: Optional[Verdict] = None, force: bool = False) -> Verdict:
        verdict = verdict or self.verify(proposal)
        if verdict.status == "BLOCK" and not force:
            raise PermissionError("FORKPROOF refused to commit a BLOCKed proposal; canonical store unchanged")
        parts = proposal.parts if isinstance(proposal, Composite) else [proposal]
        for part in parts:
            if isinstance(part, CodeChange):
                for path, text in part.files.items():
                    self.graph.run(
                        "MATCH (n:FP) WHERE n.rev = 'base' AND (n.file_path = $p OR n.path = $p OR n.uid CONTAINS $needle) "
                        "DETACH DELETE n", {"p": path, "needle": f":{path}#"})
                    self.sources[path] = text
                batch, _ = code_batch({p: self.sources[p] for p in part.files}, self.policy, rev="base")
                self.graph.write(batch)
            elif isinstance(part, WorkflowChange):
                spec = yaml.safe_load(part.text)
                self.graph.run("MATCH (n:FP) WHERE n.rev = 'base' AND n.workflow = $w DETACH DELETE n", {"w": spec["id"]})
                self.graph.run("MATCH (n:WorkflowSpec {id: $w, rev: 'base'}) DETACH DELETE n", {"w": spec["id"]})
                self.workflows[part.path] = (spec, part.text)
                self.graph.write(workflow_batch(spec, part.path, rev="base"))
            elif isinstance(part, SchemaMigration):
                self._apply_migration(self.graph, part)
                self._link_skills(self.graph, self.skills)
            elif isinstance(part, SkillChange):
                self.skills[part.path] = part.text
                self.pins.pop(part.path, None)
                self._link_skills(self.graph, {part.path: part.text})
                self.pin_skills()
        record = {"proposal": proposal.describe(), "status": verdict.status, "at": time.time()}
        self.decisions.append(record)
        b = Batch()
        b.node(f"decision:{len(self.decisions)}", "Decision", status=verdict.status,
               title=record["proposal"].get("title", ""), kind=record["proposal"].get("kind", ""),
               findings=len(verdict.findings), at=record["at"])
        self.graph.write(b)
        self._snap = None
        return verdict

    # ------------------------------------------------------------- vectors
    def find_metric(self, text: str, k: int = 5, rrf_k: int = 60) -> List[Dict[str, Any]]:
        """Hybrid retrieval over metric definitions, audited against the graph.

        Fuses two rankings with reciprocal-rank fusion: cosine over the vector
        index (meaning) and BM25 over the full-text index (wording). RRF score
        is sum(1 / (rrf_k + rank)) across the rankers a metric appears in, which
        is robust to the two scores living on different scales. The graph then
        decides whether each hit is usable; retrieval only orders candidates.
        """
        q = embed(text)
        pool = max(k * 3, 10)
        vec = self.graph.run(
            "MATCH (m:MetricDef) SEARCH m IN (VECTOR INDEX vec_metric FOR $q LIMIT $n) SCORE AS score "
            "RETURN m.id AS id, score ORDER BY score DESC", {"q": q, "n": pool})
        try:
            bm = self.graph.run(
                "MATCH (m:MetricDef) SEARCH m IN (FULLTEXT INDEX ft_semantic FOR $t LIMIT $n) SCORE AS score "
                "RETURN m.id AS id, score ORDER BY score DESC", {"t": text, "n": pool})
        except Exception:
            bm = []
        fused: Dict[str, Dict[str, Any]] = {}
        for ranker, rows_r in (("vector", vec), ("bm25", bm)):
            for rank, r in enumerate(rows_r):
                e = fused.setdefault(r["id"], {"id": r["id"], "rrf": 0.0, "vec_score": None, "bm25_rank": None})
                e["rrf"] += 1.0 / (rrf_k + rank + 1)
                if ranker == "vector":
                    e["vec_score"] = r["score"]
                else:
                    e["bm25_rank"] = rank + 1
        top = sorted(fused.values(), key=lambda e: -e["rrf"])[:k]
        ids = [e["id"] for e in top]
        if not ids:
            return []
        rank_of = {e["id"]: e for e in top}
        rows = self.graph.run(
            """
            MATCH (m:MetricDef) WHERE m.id IN $ids
            OPTIONAL MATCH (m)-[:REPLACED_BY*1..3]->(c:MetricDef)
            WHERE coalesce(c.is_deprecated, false) = false
            OPTIONAL MATCH (m)-[:MEASURES]->(col:Column)-[:HAS_PROFILE]->(:ColumnProfile)-[:OBSERVED_UNIT]->(u:UnitSignature)
            OPTIONAL MATCH (m)-[:CONFLICTS_WITH]-(x:MetricDef)
            RETURN m.id AS id, m.is_deprecated AS deprecated, m.unit AS unit, u.code AS observed_unit,
                   c.id AS canonical, m.description AS description, collect(DISTINCT x.id) AS conflicts
            """, {"ids": ids})
        merged = {r["id"]: r for r in rows}
        rows = []
        defaults = {"deprecated": False, "unit": None, "observed_unit": None, "canonical": None,
                    "description": "", "conflicts": []}
        for e in top:
            r = {**defaults, "id": e["id"], **merged.get(e["id"], {})}
            r["score"] = e["vec_score"] if e["vec_score"] is not None else 0.5
            r["rrf"] = round(e["rrf"], 5)
            r["bm25_rank"] = e["bm25_rank"]
            rows.append(r)
        out = []
        top = rows[0]["id"] if rows else None
        for r in rows:
            note = ""
            if r["deprecated"]:
                verdict = "VECTOR_ILLUSION_DEPRECATED"
                note = f"deprecated; use {r['canonical']}" if r["canonical"] else "deprecated"
            elif r["conflicts"] and r["id"] != top and top in r["conflicts"]:
                verdict = "VECTOR_ILLUSION_CONFLICT"
                note = f"different domain from {top}; not interchangeable"
            else:
                verdict = "GRAPH_VERIFIED"
            if r["observed_unit"] and r["unit"] and r["observed_unit"] != r["unit"]:
                note = (note + "; " if note else "") + f"stored in {r['observed_unit']}, reported in {r['unit']}"
            out.append({**r, "raw_cosine": relate_score_to_raw_cosine(r["score"]), "verdict": verdict, "note": note,
                        "use": r["canonical"] if r["deprecated"] and r["canonical"] else r["id"]})
        return out

    def close(self) -> None:
        self.graph.close()
        if self.duck is not None:
            self.duck.close()
