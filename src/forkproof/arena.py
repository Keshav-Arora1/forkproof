"""Model arena: free LLMs attempt the same tasks, FORKPROOF judges every one.

Each model gets a natural-language task and the schema. FORKPROOF verifies its
first SQL in a fork (the "raw" attempt), then feeds the witness back and lets
the model try again until SAFE or the round budget runs out (the "guided"
attempt). The point is not which model is smartest; it is that a verifier plus
the proof turns an unreliable free model into one that lands on the correct,
data-checked query. The router keeps every provider under its rate limit.
"""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .agents import ChatAgent, RoutedClient, verify_and_repair
from .proposals import SqlChange


@dataclass
class Task:
    id: str
    prompt: str
    metric: str


DEFAULT_TASKS: List[Task] = [
    Task("weekly_revenue", "Weekly net revenue in dollars for the finance report.", "net_revenue"),
    Task("revenue_by_region", "Total net revenue in dollars for each customer region.", "net_revenue"),
    Task("total_revenue", "Our total net revenue in dollars.", "net_revenue"),
    Task("open_ar", "Open receivables in dollars for the collections team.", "open_receivables"),
]


@dataclass
class Attempt:
    model: str
    provider: str
    task: str
    raw_status: str = "ERROR"
    raw_codes: List[str] = field(default_factory=list)
    final_status: str = "ERROR"
    rounds: int = 0
    reached_safe: bool = False
    fixed_by_feedback: bool = False
    latency_ms: float = 0.0
    tokens: int = 0
    error: str = ""
    sql: str = ""


def _run_one(ws: Any, router: Any, provider: str, model: str, label: str, task: Task, max_rounds: int,
             brief: str) -> Attempt:
    client = RoutedClient(router, provider, model, label=label)
    agent = ChatAgent(client, name=label, brief=brief)
    att = Attempt(model=label, provider=provider, task=task.id)
    t0 = time.perf_counter()
    try:
        first = agent.first(task.prompt, ws, metric=task.metric)
    except Exception as exc:
        att.error = f"{type(exc).__name__}: {exc}"[:200]
        att.latency_ms = (time.perf_counter() - t0) * 1000
        return att
    try:
        steps = verify_and_repair(ws, first, agent=agent, task=task.prompt, max_rounds=max_rounds,
                                  fallback_to_rules=False)
    except Exception as exc:
        att.error = f"{type(exc).__name__}: {exc}"[:200]
        att.latency_ms = (time.perf_counter() - t0) * 1000
        return att
    att.raw_status = steps[0].verdict.status
    att.raw_codes = [f.code for f in steps[0].verdict.findings]
    att.final_status = steps[-1].verdict.status
    att.rounds = len(steps)
    att.reached_safe = steps[-1].verdict.status in {"SAFE", "WARN"}
    att.fixed_by_feedback = att.reached_safe and steps[0].verdict.status not in {"SAFE", "WARN"}
    att.sql = getattr(steps[-1].proposal, "sql", "")
    att.latency_ms = (time.perf_counter() - t0) * 1000
    att.tokens = client.tokens["prompt"] + client.tokens["completion"]
    return att


def run_arena(ws: Any, router: Any, tasks: Optional[List[Task]] = None,
              models: Optional[List[Tuple[str, str, str]]] = None, max_rounds: int = 3,
              workers: int = 4, progress: bool = False) -> Dict[str, Any]:
    tasks = tasks or DEFAULT_TASKS
    models = router.available_models(models)
    if not models:
        raise RuntimeError("no providers configured; set GROQ_API_KEY, NVIDIA_API_KEY, GEMINI_API_KEY, "
                           "or CLOUDFLARE_API_TOKEN + CLOUDFLARE_ACCOUNT_ID")
    from .agents import schema_brief

    jobs = [(p, m, label, t) for (p, m, label) in models for t in tasks]
    attempts: List[Attempt] = []
    ws.snapshot()  # warm the shared snapshot before parallel forks
    brief = schema_brief(ws)  # read the canonical connection once, on this thread
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(_run_one, ws, router, p, m, label, t, max_rounds, brief): (label, t.id)
                for (p, m, label, t) in jobs}
        for fut in as_completed(futs):
            att = fut.result()
            attempts.append(att)
            if progress:
                tag = "ok " if att.reached_safe else ("err" if att.error else "   ")
                print(f"  {tag} {att.model:<22} {att.task:<18} raw {att.raw_status:<10} -> {att.final_status:<10} "
                      f"{att.rounds}r {att.latency_ms:6.0f}ms {att.error}")
    by_model: Dict[str, Dict[str, Any]] = {}
    for a in attempts:
        row = by_model.setdefault(a.model, {"model": a.model, "provider": a.provider, "tasks": 0, "raw_safe": 0,
                                            "guided_safe": 0, "fixed_by_feedback": 0, "errors": 0,
                                            "rounds_total": 0, "latency_total": 0.0, "tokens": 0})
        row["tasks"] += 1
        row["raw_safe"] += 1 if a.raw_status in {"SAFE", "WARN"} else 0
        row["guided_safe"] += 1 if a.reached_safe else 0
        row["fixed_by_feedback"] += 1 if a.fixed_by_feedback else 0
        row["errors"] += 1 if a.error else 0
        row["rounds_total"] += a.rounds
        row["latency_total"] += a.latency_ms
        row["tokens"] += a.tokens
    leaderboard = sorted(by_model.values(), key=lambda r: (-r["guided_safe"], -r["fixed_by_feedback"], r["latency_total"]))
    for r in leaderboard:
        r["avg_rounds"] = round(r["rounds_total"] / r["tasks"], 2) if r["tasks"] else 0
        r["avg_latency_ms"] = round(r["latency_total"] / r["tasks"], 0) if r["tasks"] else 0
    totals = {
        "models": len(models), "tasks": len(tasks), "attempts": len(attempts),
        "raw_safe": sum(1 for a in attempts if a.raw_status in {"SAFE", "WARN"}),
        "guided_safe": sum(1 for a in attempts if a.reached_safe),
        "fixed_by_feedback": sum(1 for a in attempts if a.fixed_by_feedback),
        "errors": sum(1 for a in attempts if a.error),
    }
    return {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "totals": totals,
            "leaderboard": leaderboard, "attempts": [asdict(a) for a in attempts],
            "budgets": router.budget_report()}
