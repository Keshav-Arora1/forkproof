"""Proposers and the verify-repair loop.

FORKPROOF does not need a strong model. The loop is:

    propose -> fork -> gates -> witness -> feedback -> propose again

``RuleRepairAgent`` uses only the repair hints the gates emit, so it needs
no model at all. ``ChatAgent`` talks to any OpenAI-compatible endpoint
(Ollama, LM Studio, vLLM, Groq, OpenRouter, Gemini, OpenAI); ``HFAgent``
runs a small local Hugging Face model, which works on a free Colab or
Kaggle GPU. Weak models are fine: the gates catch what they get wrong and
the witness tells them exactly what to fix.
"""
from __future__ import annotations

import json
import os
import re
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

import sqlglot
import yaml
from sqlglot import exp

from .proposals import SqlChange, WorkflowChange
from .verdict import Verdict

_SQL_BLOCK = re.compile(r"```(?:sql|duckdb)?\s*\n(.*?)```", re.S | re.I)


# ------------------------------------------------------------------ rules

def _alias_for(tree: exp.Expression, table: str) -> str:
    for t in tree.find_all(exp.Table):
        if t.name == table:
            return t.alias_or_name
    return table


def _requalify(pred: str, alias: str) -> exp.Expression:
    node = sqlglot.parse_one(pred, read="duckdb")

    def fix(n: exp.Expression) -> exp.Expression:
        if isinstance(n, exp.Column):
            return exp.column(n.name, table=alias)
        return n

    return node.transform(fix)


def repair_sql(sql: str, verdict: Verdict, templates: Dict[str, str]) -> Tuple[str, List[str]]:
    """Apply the gates' repair hints to a SQL proposal."""
    notes: List[str] = []
    for f in verdict.findings:
        r = f.repair or {}
        if r.get("kind") == "replace_metric" and r.get("replacement") and templates.get(r["replacement"]):
            notes.append(f"replaced deprecated {r['metric']} with canonical {r['replacement']} definition")
            return templates[r["replacement"]].strip(), notes
    tree = sqlglot.parse_one(sql, read="duckdb")
    select = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
    for f in verdict.findings:
        r = f.repair or {}
        kind = r.get("kind")
        if kind == "pre_aggregate_or_drop_join":
            table = r["join_table"]
            alias = _alias_for(select, table)
            used_outside = [c for c in select.find_all(exp.Column) if c.table == alias and not c.find_ancestor(exp.Join)]
            if not used_outside:
                select.set("joins", [j for j in (select.args.get("joins") or []) if j.this.alias_or_name != alias])
                notes.append(f"dropped join to {table}: none of its columns are used and it multiplies rows")
        elif kind == "rescale":
            col = r["column"].split(".")[1]
            for agg in list(select.find_all(exp.Sum)):
                if any(c.name == col for c in agg.find_all(exp.Column)) and not isinstance(agg.parent, exp.Div):
                    agg.replace(exp.Div(this=agg.copy(), expression=exp.Literal.number(r["divide_by"])))
                    notes.append(f"divided SUM({col}) by {r['divide_by']:g} to report dollars")
        elif kind == "add_filter":
            pred = r["predicate"]
            table, column = pred.split()[0].split(".")
            alias = _alias_for(select, table)
            where = select.args.get("where")
            conds = []
            if where is not None:
                conds = list(where.this.flatten()) if isinstance(where.this, exp.And) else [where.this]
                if f.code == "FILTER_LEAKS_EXCLUDED_ROWS":
                    conds = [c for c in conds if not any(col.name == column for col in c.find_all(exp.Column))]
            conds.append(_requalify(pred, alias))
            new_where = conds[0]
            for c in conds[1:]:
                new_where = exp.And(this=new_where, expression=c)
            select.set("where", exp.Where(this=new_where))
            notes.append(f"enforced `{pred}`")
    return select.sql(dialect="duckdb", pretty=True), notes


def repair_workflow(text: str, verdict: Verdict) -> Tuple[str, List[str]]:
    spec = yaml.safe_load(text)
    notes = []
    for f in verdict.findings:
        r = f.repair or {}
        if r.get("kind") == "idempotency_key":
            for actor_name, actor in spec["actors"].items():
                for step in actor["steps"]:
                    if step.get("op") == "effect" and step.get("name") == r["effect"] and not step.get("idempotency_key"):
                        res = next(iter(spec.get("resources") or {"request": {}}))
                        step["idempotency_key"] = f"{res}.id"
                        notes.append(f"added idempotency_key {res}.id to {r['effect']} in {actor_name}")
        elif r.get("kind") == "order_locks":
            order = r.get("order") or []
            for name, actor in spec["actors"].items():
                steps = actor["steps"]
                lock_positions = [i for i, s in enumerate(steps) if s.get("op") == "lock"]
                locks = [steps[i] for i in lock_positions]
                ranked = sorted(locks, key=lambda s: order.index(s["lock"]) if s["lock"] in order else len(order))
                if [s["lock"] for s in ranked] != [s["lock"] for s in locks]:
                    for i, s in zip(lock_positions, ranked):
                        steps[i] = s
                    unlock_positions = [i for i, s in enumerate(steps) if s.get("op") == "unlock"]
                    unlocks = [steps[i] for i in unlock_positions]
                    rev = sorted(unlocks, key=lambda s: -(order.index(s["lock"]) if s["lock"] in order else -1))
                    for i, s in zip(unlock_positions, rev):
                        steps[i] = s
                    notes.append(f"{name} now acquires locks in global order {order}")
    return yaml.safe_dump(spec, sort_keys=False), notes


class RuleRepairAgent:
    """Zero-model agent: applies the gates' own repair hints."""

    name = "rules (no model)"

    def __init__(self, templates: Optional[Dict[str, str]] = None):
        self.templates = templates or {}

    def revise(self, proposal: Any, verdict: Verdict, task: str = "") -> Tuple[Optional[Any], List[str]]:
        if isinstance(proposal, SqlChange):
            new_sql, notes = repair_sql(proposal.sql, verdict, self.templates)
            if new_sql.strip() == proposal.sql.strip():
                return None, notes
            metric = proposal.metric
            for f in verdict.findings:
                if (f.repair or {}).get("kind") == "replace_metric":
                    metric = f.repair["replacement"]
            return SqlChange(new_sql, metric=metric, title=f"{proposal.title} (repaired)"), notes
        if isinstance(proposal, WorkflowChange):
            new_text, notes = repair_workflow(proposal.text, verdict)
            if not notes:
                return None, notes
            return WorkflowChange(proposal.path, new_text, title=f"{proposal.title} (repaired)"), notes
        return None, ["no automatic repair for this proposal type; see the witness"]


# ------------------------------------------------------------------ models

PRESETS = {
    "ollama": ("http://localhost:11434/v1", "OLLAMA_API_KEY", "qwen2.5-coder:7b"),
    "lmstudio": ("http://localhost:1234/v1", "LMSTUDIO_API_KEY", "local-model"),
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY", "openai/gpt-oss-20b"),
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", "meta-llama/llama-3.1-8b-instruct:free"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY", "gemini-flash-lite-latest"),
    "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY", "gpt-4o-mini"),
}


@dataclass
class ChatClient:
    base_url: str
    model: str
    api_key: str = ""
    timeout: float = 60.0
    calls: int = 0
    tokens: Dict[str, int] = field(default_factory=lambda: {"prompt": 0, "completion": 0})

    @classmethod
    def preset(cls, name: str, model: Optional[str] = None, api_key: Optional[str] = None) -> "ChatClient":
        base, env, default_model = PRESETS[name]
        return cls(base_url=os.environ.get("FORKPROOF_BASE_URL", base), model=model or os.environ.get("FORKPROOF_MODEL", default_model),
                   api_key=api_key if api_key is not None else os.environ.get(env, ""))

    def chat(self, messages: List[Dict[str, str]], temperature: float = 0.0) -> str:
        body = json.dumps({"model": self.model, "messages": messages, "temperature": temperature}).encode("utf-8")
        req = urllib.request.Request(self.base_url.rstrip("/") + "/chat/completions", data=body, method="POST",
                                     headers={"Content-Type": "application/json",
                                              # Some gateways (Groq's Cloudflare front) reject the default
                                              # urllib agent, so always send a real User-Agent.
                                              "User-Agent": "forkproof/0.1 (+https://github.com/forkproof)",
                                              **({"Authorization": f"Bearer {self.api_key}"} if self.api_key else {})})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        self.calls += 1
        usage = data.get("usage") or {}
        self.tokens["prompt"] += int(usage.get("prompt_tokens", 0) or 0)
        self.tokens["completion"] += int(usage.get("completion_tokens", 0) or 0)
        msg = data["choices"][0]["message"]
        return msg.get("content") or msg.get("reasoning") or ""


class RoutedClient:
    """A ChatClient-shaped adapter over the rate-limited Router.

    Bound to one (provider, model) for the arena. Set ``failover=True`` to let
    it fall back to any other available model when its own provider errors.
    """

    def __init__(self, router: Any, provider: str, model: str, label: Optional[str] = None, failover: bool = False):
        self.router = router
        self.provider = provider
        self.model = label or model
        self._provider_id = provider
        self._model_id = model
        self.failover = failover
        self.calls = 0
        self.tokens = {"prompt": 0, "completion": 0}
        self.last = {}

    def chat(self, messages: List[Dict[str, str]], temperature: float = 0.0) -> str:
        order = [(self._provider_id, self._model_id)]
        if self.failover:
            from .providers import DEFAULT_MODELS

            order += [(p, m) for p, m, _ in self.router.available_models(DEFAULT_MODELS)
                      if (p, m) != (self._provider_id, self._model_id)]
        last_err = None
        for prov, model in order:
            try:
                budget = 950 if any(k in model for k in ("gpt-oss", "nemotron", "qwen3")) else 500
                r = self.router.chat_with_retry(prov, model, messages, attempts=4, temperature=temperature, max_tokens=budget)
            except Exception as exc:
                last_err = exc
                continue
            self.calls += 1
            u = r.get("usage") or {}
            self.tokens["prompt"] += int(u.get("prompt_tokens", 0) or 0)
            self.tokens["completion"] += int(u.get("completion_tokens", 0) or 0)
            self.last = {"provider": r["provider"], "model": r["model"], "latency_ms": r["latency_ms"]}
            return r["text"]
        raise last_err if last_err else RuntimeError("no provider available")


class HFClient:
    """Local Hugging Face model; no key, runs on a free Colab/Kaggle GPU or on CPU (slowly)."""

    def __init__(self, model: str = "Qwen/Qwen2.5-Coder-1.5B-Instruct", max_new_tokens: int = 400):
        from transformers import pipeline  # type: ignore

        self.model = model
        self.pipe = pipeline("text-generation", model=model, device_map="auto")
        self.max_new_tokens = max_new_tokens
        self.calls = 0
        self.tokens = {"prompt": 0, "completion": 0}

    def chat(self, messages: List[Dict[str, str]], temperature: float = 0.0) -> str:
        out = self.pipe(messages, max_new_tokens=self.max_new_tokens, do_sample=False)
        self.calls += 1
        return out[0]["generated_text"][-1]["content"]


def schema_brief(ws: Any) -> str:
    lines = ["Tables (DuckDB):"]
    for r in ws.query("MATCH (t:Table)-[:HAS_COLUMN]->(c:Column) WITH t, collect(c.name) AS cols "
                      "RETURN t.name AS t, cols, t.description AS d ORDER BY t"):
        lines.append(f"  {r['t']}({', '.join(sorted(r['cols']))})  -- {r['d'] or ''}")
    lines.append("")
    lines.append("Metrics. Use the exact table, column, unit, and filters given; do not substitute another table.")
    for r in ws.query(
        "MATCH (m:MetricDef) "
        "OPTIONAL MATCH (m)-[:MEASURES]->(c:Column) "
        "OPTIONAL MATCH (m)-[:REPLACED_BY]->(rep:MetricDef) "
        "RETURN m.id AS id, m.description AS d, m.is_deprecated AS dep, m.unit AS unit, m.aggregation AS agg, "
        "c.fqn AS measures, rep.id AS replacement, "
        "[ (m)-[rf:REQUIRES_FILTER]->() | rf.predicate ] AS filters ORDER BY m.id"):
        if r["dep"]:
            lines.append(f"  {r['id']}: deprecated, use {r['replacement']} instead.")
            continue
        parts = [f"  {r['id']}: {r['d']}"]
        if r["measures"]:
            parts.append(f"    {r['agg'] or 'SUM'}({r['measures']}), reported in {r['unit']}.")
        if r["measures"] and (r["unit"] or "").lower() == "dollars" and str(r["measures"]).endswith("_cents"):
            parts.append("    The column is in cents, so divide by 100.0 for dollars.")
        if r["filters"]:
            parts.append("    Required filters: " + "; ".join(sorted(r["filters"])) + ".")
        lines.append("\n".join(parts))
    return "\n".join(lines)


class ChatAgent:
    """Any chat model, strong or weak, driven by FORKPROOF feedback."""

    def __init__(self, client: Any, name: Optional[str] = None, brief: Optional[str] = None):
        self.client = client
        self.name = name or getattr(client, "model", "chat model")
        # Relate connections are thread-affine; a cached brief lets the agent
        # run on a worker thread without touching the canonical connection.
        self.brief = brief

    def _ask(self, task: str, brief: str, feedback: str = "", previous: str = "") -> str:
        system = ("You write one DuckDB SQL query. Reply with the query in a ```sql block and nothing else. "
                  "Name the output column after the metric.")
        user = f"Task: {task}\n\n{brief}"
        if previous:
            user += f"\n\nYour previous query:\n```sql\n{previous}\n```"
        if feedback:
            user += ("\n\nA verifier ran your query against the real data and rejected it. "
                     f"Fix every finding:\n{feedback}")
        text = self.client.chat([{"role": "system", "content": system}, {"role": "user", "content": user}])
        m = _SQL_BLOCK.search(text)
        return (m.group(1) if m else text).strip().rstrip(";")

    def _brief(self, ws: Any) -> str:
        if self.brief is not None:
            return self.brief
        return schema_brief(ws) if ws else ""

    def first(self, task: str, ws: Any, metric: Optional[str] = None) -> SqlChange:
        return SqlChange(self._ask(task, self._brief(ws)), metric=metric, title=f"{self.name}: {task[:60]}")

    def revise(self, proposal: Any, verdict: Verdict, task: str = "", ws: Any = None) -> Tuple[Optional[Any], List[str]]:
        if not isinstance(proposal, SqlChange):
            return None, ["chat agent only revises SQL"]
        sql = self._ask(task, self._brief(ws), verdict.frontier.get("text", ""), proposal.sql)
        return SqlChange(sql, metric=proposal.metric, title=f"{self.name}: revision"), ["model revision from witness feedback"]


# ------------------------------------------------------------------ loop

@dataclass
class LoopStep:
    round: int
    agent: str
    proposal: Any
    verdict: Verdict
    notes: List[str]


def verify_and_repair(ws: Any, proposal: Any, agent: Any = None, task: str = "", max_rounds: int = 4,
                      fallback_to_rules: bool = True) -> List[LoopStep]:
    """Verify, feed the witness back to the agent, repeat until SAFE/WARN or out of rounds."""
    templates = {m: (d or {}).get("sql", "") for m, d in ((ws.spec.get("ontology", {}).get("metrics")) or {}).items()}
    rules = RuleRepairAgent(templates)
    agent = agent or rules
    steps: List[LoopStep] = []
    current = proposal
    for rnd in range(1, max_rounds + 1):
        verdict = ws.verify(current)
        steps.append(LoopStep(rnd, getattr(agent, "name", "agent"), current, verdict, []))
        if verdict.status in {"SAFE", "WARN"}:
            break
        if verdict.status == "INCOMPLETE" and not any(f.severity == "BLOCK" for f in verdict.findings):
            break
        try:
            if isinstance(agent, ChatAgent):
                nxt, notes = agent.revise(current, verdict, task, ws)
            else:
                nxt, notes = agent.revise(current, verdict, task)
        except Exception as exc:
            nxt, notes = None, [f"agent error: {exc}"]
        if nxt is None and fallback_to_rules and agent is not rules:
            nxt, more = rules.revise(current, verdict, task)
            notes += [f"rules: {n}" for n in more]
        steps[-1].notes = notes
        if nxt is None:
            break
        current = nxt
    return steps
