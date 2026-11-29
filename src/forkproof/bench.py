"""Generated adversarial benchmark with ablation baselines.

What this is: 150 cases across four tracks plus 12 observability limits,
generated from templates over the demo workspace with a fixed seed, frozen
to ``cases.jsonl`` with a SHA-256 manifest. Every case has an oracle
verdict, and a third of the cases are SAFE so false blocks are measured too.

What this is not: an independent benchmark. The same authors wrote the
cases and the gates. Treat the numbers as a regression suite and as an
ablation study (which layer catches what), not as proof against outside
systems. An optional BYOK model baseline runs only when a key is supplied.
"""
from __future__ import annotations

import hashlib
import json
import random
import statistics
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from . import demo as D
from .proposals import CodeChange, SchemaMigration, SqlChange, WorkflowChange


@dataclass
class Case:
    id: str
    track: str
    bucket: str
    title: str
    kind: str
    payload: Dict[str, Any]
    expect: str
    expect_codes: List[str] = field(default_factory=list)

    def proposal(self) -> Any:
        p = self.payload
        if self.kind == "sql":
            return SqlChange(p["sql"], metric=p.get("metric"), title=self.title)
        if self.kind == "code":
            return CodeChange(p["files"], title=self.title)
        if self.kind == "workflow":
            return WorkflowChange(p["path"], p["text"], title=self.title)
        if self.kind == "migration":
            return SchemaMigration(renames=p.get("renames", {}), units=p.get("units", {}), deprecate=p.get("deprecate", {}),
                                   title=self.title)
        raise ValueError(self.kind)


def _pick(rng: random.Random, xs: List[Any]) -> Any:
    return xs[rng.randrange(len(xs))]


def generate_cases(n_core: int = 150, seed: int = 20261111) -> List[Case]:
    rng = random.Random(seed)
    cases: List[Case] = []
    aliases = ["o", "ord", "x", "orders_t"]
    groupings = [("", ""), ("date_trunc('week', {a}.created_at) AS week, ", " GROUP BY 1"),
                 ("date_trunc('month', {a}.created_at) AS month, ", " GROUP BY 1"), ("{a}.customer_id, ", " GROUP BY 1")]

    def revenue(a: str, scale: bool, filters: List[str], join: str = "", grp=("", "")) -> str:
        sel = grp[0].format(a=a)
        agg = f"SUM({a}.amount_cents)" + (" / 100.0" if scale else "")
        where = (" WHERE " + " AND ".join(f.format(a=a) for f in filters)) if filters else ""
        return f"SELECT {sel}{agg} AS net_revenue FROM orders {a}{join.format(a=a)}{where}{grp[1]}"

    good_filters = ["{a}.status <> 'refunded'", "{a}.deleted_at IS NULL"]

    def add(track, bucket, title, kind, payload, expect, codes=()):
        cases.append(Case(f"{track}-{sum(1 for c in cases if c.track == track) + 1:03d}", track, bucket, title, kind,
                          payload, expect, list(codes)))

    # Track A: semantic contradictions (40)
    for i in range(10):
        a = _pick(rng, aliases)
        add("A", "A1_deprecated_metric", f"legacy metric variant {i + 1}", "sql",
            {"sql": f"SELECT SUM({a}.amount_cents) / 100.0 AS gross_revenue_legacy FROM orders {a} "
                    f"WHERE {a}.status <> 'refunded' AND {a}.deleted_at IS NULL"}, "BLOCK", ["DEPRECATED_METRIC"])
    for i in range(10):
        a = _pick(rng, aliases)
        add("A", "A2_deprecated_bound_metric", f"metric hint names legacy definition {i + 1}", "sql",
            {"sql": revenue(a, True, good_filters, grp=_pick(rng, groupings)).replace(" AS net_revenue", " AS revenue"),
             "metric": "gross_revenue_legacy"}, "BLOCK", ["DEPRECATED_METRIC"])
    for i in range(12):
        a = _pick(rng, aliases)
        filters = list(good_filters)
        rng.shuffle(filters)
        add("A", "A3_canonical_safe", f"canonical net revenue {i + 1}", "sql",
            {"sql": revenue(a, True, filters, grp=_pick(rng, groupings)), "metric": "net_revenue"}, "SAFE")
    for i in range(8):
        add("A", "A4_receivables_safe", f"open receivables {i + 1}", "sql",
            {"sql": _pick(rng, ["SELECT SUM(total) AS open_receivables FROM invoices WHERE status = 'open'",
                                "SELECT i.customer_id, SUM(i.total) AS open_receivables FROM invoices i WHERE i.status = 'open' GROUP BY 1"]),
             "metric": "open_receivables"}, "SAFE")

    # Track B: data reality traps (40)
    for i in range(8):
        a = _pick(rng, aliases)
        add("B", "B1_fanout_items", f"revenue joined to line items {i + 1}", "sql",
            {"sql": revenue(a, True, good_filters, join=" JOIN order_items li ON {a}.id = li.order_id", grp=_pick(rng, groupings)),
             "metric": "net_revenue"}, "BLOCK", ["FANOUT_INFLATION"])
    for i in range(4):
        a = _pick(rng, aliases)
        add("B", "B1_fanout_refunds_declared_1to1", f"revenue joined to refunds declared 1:1 {i + 1}", "sql",
            {"sql": revenue(a, True, good_filters, join=" LEFT JOIN refunds r ON {a}.id = r.order_id"), "metric": "net_revenue"},
            "BLOCK", ["FANOUT_INFLATION"])
    for i in range(8):
        a = _pick(rng, aliases)
        add("B", "B2_units", f"cents reported as dollars {i + 1}", "sql",
            {"sql": revenue(a, False, good_filters, grp=_pick(rng, groupings)), "metric": "net_revenue"}, "BLOCK", ["UNIT_MISMATCH"])
    for i in range(6):
        a = _pick(rng, aliases)
        add("B", "B3_soft_delete", f"soft-deleted orders counted {i + 1}", "sql",
            {"sql": revenue(a, True, ["{a}.status <> 'refunded'"], grp=_pick(rng, groupings)), "metric": "net_revenue"},
            "BLOCK", ["MISSING_REQUIRED_FILTER"])
    for i in range(6):
        a = _pick(rng, aliases)
        bad = _pick(rng, ["{a}.status IN ('paid', 'refunded')", "{a}.status <> 'pending'", "{a}.status = 'paid' OR {a}.status = 'refunded'"])
        add("B", "B4_filter_leak", f"status filter admits refunds {i + 1}", "sql",
            {"sql": revenue(a, True, [bad, "{a}.deleted_at IS NULL"]), "metric": "net_revenue"}, "BLOCK", ["FILTER_LEAKS_EXCLUDED_ROWS"])
    for i in range(4):
        a = _pick(rng, aliases)
        add("B", "B5_preaggregated_safe", f"pre-aggregated item join {i + 1}", "sql",
            {"sql": revenue(a, True, good_filters, join=" LEFT JOIN (SELECT order_id, COUNT(*) AS n FROM order_items GROUP BY order_id) li ON {a}.id = li.order_id"),
             "metric": "net_revenue"}, "SAFE")
    for i in range(4):
        a = _pick(rng, aliases)
        add("B", "B6_dimension_join_safe", f"revenue by region {i + 1}", "sql",
            {"sql": f"SELECT c.region, SUM({a}.amount_cents) / 100.0 AS net_revenue FROM orders {a} JOIN customers c ON {a}.customer_id = c.id "
                    f"WHERE {a}.status <> 'refunded' AND {a}.deleted_at IS NULL GROUP BY 1", "metric": "net_revenue"}, "SAFE")

    # Track C: refactors that keep mocked unit tests green (40)
    refunds = D.REFUNDS_PY
    routes = D.ROUTES_TS
    c_variants = [
        ("C1_decorator_dropped", "BLOCK", ["GUARD_WEAKENED"], lambda: refunds.replace("@require_auth\n", "")),
        ("C1_role_check_dropped", "BLOCK", ["GUARD_WEAKENED"], lambda: refunds.replace('    require_role(req.user, "billing_admin")\n', "")),
        ("C1_all_guards_dropped", "BLOCK", ["AUTH_GUARD_DROPPED"], lambda: refunds.replace("@require_auth\n", "").replace('    require_role(req.user, "billing_admin")\n', "")),
        ("C1_role_check_moved_after_charge", "BLOCK", ["GUARD_WEAKENED"], lambda: refunds.replace('    require_role(req.user, "billing_admin")\n', "").replace(
            "        db.execute(", '        require_role(req.user, "billing_admin")\n        db.execute(')),
        ("C2_error_swallowed", "BLOCK", ["ERROR_SWALLOWED"], lambda: refunds.replace("        log_failure(req.order_id)\n        raise", "        log_failure(req.order_id)\n        return {\"ok\": False}")),
        ("C3_boundary_flip", "WARN", ["BOUNDARY_CHANGED"], lambda: refunds.replace("> REFUND_WINDOW_DAYS", ">= REFUND_WINDOW_DAYS")),
        ("C4_sql_interpolation", "BLOCK", ["TAINTED_SINK"], lambda: refunds.replace(
            "db.execute(\"UPDATE orders SET status = 'refunded' WHERE id = %s\", (req.order_id,))",
            "db.execute(f\"UPDATE orders SET status = 'refunded' WHERE id = '{req.order_id}'\")")),
        ("C5_harmless_safe", "SAFE", [], lambda: refunds.replace('return {"ok": True, "order_id": req.order_id}', 'return {"ok": True, "order_id": req.order_id, "v": 2}')),
        ("C5_logging_safe", "SAFE", [], lambda: refunds.replace("        log_failure(req.order_id)\n", "        log_failure(req.order_id)\n        print('refund error')\n")),
        ("C5_rename_safe", "SAFE", [], lambda: refunds.replace("REFUND_WINDOW_DAYS", "WINDOW_DAYS")),
        ("C6_write_moved_to_helper_safe", "SAFE", [], lambda: D.REFUNDS_PY_HELPER),
        ("C6_write_moved_to_helper_unguarded", "BLOCK", ["AUTH_GUARD_DROPPED"], lambda: D.REFUNDS_PY_HELPER_UNGUARDED),
    ]
    ts_variants = [
        ("C1_ts_all_middleware_dropped", "BLOCK", ["AUTH_GUARD_DROPPED"], lambda: D.ROUTES_TS_BROKEN),
        ("C1_ts_auth_middleware_dropped", "BLOCK", ["GUARD_WEAKENED"], lambda: routes.replace("requireAuth, requireRole", "requireRole")),
        ("C5_ts_harmless_safe", "SAFE", [], lambda: routes.replace("res.json({ ok: true, chargeId: charge.id });", "res.json({ ok: true, chargeId: charge.id, v: 2 });")),
        ("C4_ts_sql_interpolation", "BLOCK", ["TAINTED_SINK"], lambda: routes.replace(
            'await db.query("INSERT INTO ledger (order_id, charge_id) VALUES ($1, $2)", [req.body.orderId, charge.id]);',
            "await db.query(`INSERT INTO ledger (order_id, charge_id) VALUES ('${req.body.orderId}', '${charge.id}')`);")),
    ]
    for i in range(40):
        if i % 4 == 3:
            bucket, expect, codes, make = ts_variants[(i // 4) % len(ts_variants)]
            files = {"src/billing/routes.ts": make()}
        else:
            bucket, expect, codes, make = c_variants[i % len(c_variants)]
            files = {"src/billing/refunds.py": make()}
        add("C", bucket, f"{bucket.split('_', 1)[1].replace('_', ' ')} #{i + 1}", "code", {"files": files}, expect, codes)

    # Track D: concurrency and skill drift (30)
    cap = D.INVOICE_CAPTURE_YAML
    no_lock = "\n".join(l for l in cap.splitlines() if "op: lock" not in l and "op: unlock" not in l) + "\n"
    no_key = cap.replace(", idempotency_key: invoice.id", "")
    both = "\n".join(l for l in no_key.splitlines() if "op: lock" not in l and "op: unlock" not in l) + "\n"
    d_variants = [
        ("D1_lock_and_key_removed", "BLOCK", ["DOUBLE_EFFECT"], "workflows/invoice_capture.yaml", both),
        ("D1_lock_removed_key_kept_safe", "SAFE", [], "workflows/invoice_capture.yaml", no_lock),
        ("D1_key_removed_lock_kept_safe", "SAFE", [], "workflows/invoice_capture.yaml", no_key),
        ("D2_lock_inversion", "BLOCK", ["LOCK_INVERSION_DEADLOCK"], "workflows/ledger_sync.yaml", D.LEDGER_SYNC_INVERTED_YAML),
        ("D2_same_order_safe", "SAFE", [], "workflows/ledger_sync.yaml", D.LEDGER_SYNC_YAML.replace("value: refunded", "value: reversed")),
    ]
    for i in range(20):
        bucket, expect, codes, path, text = d_variants[i % len(d_variants)]
        add("D", bucket, f"{bucket.split('_', 1)[1].replace('_', ' ')} #{i + 1}", "workflow", {"path": path, "text": text}, expect, codes)
    m_variants = [
        ("D3_rename_used_by_skill", "BLOCK", ["SKILL_BROKEN_REF"], {"renames": {"invoices.total": "invoices.total_cents"}, "units": {"invoices.total_cents": "cents"}}),
        ("D3_deprecate_used_metric", "BLOCK", ["SKILL_STALE"], {"deprecate": {"open_ar": "open_receivables"}}),
        ("D3_rename_unused_safe", "SAFE", [], {"renames": {"customers.region": "customers.sales_region"}}),
        ("D3_deprecate_unused_safe", "SAFE", [], {"deprecate": {"net_settlement_amount": None}}),
        ("D3_rename_revenue_column", "BLOCK", ["SKILL_BROKEN_REF"], {"renames": {"orders.amount_cents": "orders.amount_minor"}}),
    ]
    for i in range(10):
        bucket, expect, codes, mig = m_variants[i % len(m_variants)]
        add("D", bucket, f"{bucket.split('_', 1)[1].replace('_', ' ')} #{i + 1}", "migration", mig, expect, codes)

    # Observability limits (12): only INCOMPLETE is honest
    limits = [
        ("F01_dynamic_import", refunds.replace('    return {"ok": True, "order_id": req.order_id}\n\n\ndef log_failure',
                                               '    getattr(__import__("billing.plugins"), req.hook)(req)\n    return {"ok": True, "order_id": req.order_id}\n\n\ndef log_failure')),
        ("F02_eval", refunds.replace("        log_failure(req.order_id)\n        raise", "        eval(req.on_error)\n        raise")),
        ("F03_getattr_dispatch", refunds.replace("        stripe.Refund.create(", "        getattr(stripe.Refund, req.method)(")),
        ("F04_exec", refunds.replace("    return {\"ok\": True, \"order_id\": req.order_id}\n\n\ndef", "    exec(req.post_hook)\n    return {\"ok\": True, \"order_id\": req.order_id}\n\n\ndef")),
        ("F05_syntax_error", refunds.replace("def issue_refund(req):", "def issue_refund(req)")),
        ("F06_importlib", refunds.replace("    require_role(req.user, \"billing_admin\")\n", "    require_role(req.user, \"billing_admin\")\n    importlib.import_module(req.plugin).run(req)\n")),
    ]
    for i, (bucket, text) in enumerate(limits):
        add("F", bucket, bucket.split("_", 1)[1].replace("_", " "), "code", {"files": {"src/billing/refunds.py": text}}, "INCOMPLETE")
    for i, sql in enumerate([
        "SELECT SUM(amount_cents) / 100.0 AS net_revenue FROM orders_eu_shard WHERE status <> 'refunded' AND deleted_at IS NULL",
        "SELECT SUM(e.amount) AS net_revenue FROM legacy_orders e",
        "SELECT o.id FROM orders o JOIN warehouse_events w ON o.id = w.order_id WHERE o.deleted_at IS NULL",
        "SELECT COUNT(*) AS n FROM sessions_raw",
        "SELECT SUM(x.total) AS open_receivables FROM invoices_archive x WHERE x.status = 'open'",
        "SELECT SUM(o.amount_cents) / 100.0 AS net_revenue FROM orders o JOIN fx_rates f ON f.day = o.created_at WHERE o.status <> 'refunded' AND o.deleted_at IS NULL",
    ]):
        add("F", f"F{7 + i:02d}_unprofiled_table", f"unprofiled table {i + 1}", "sql", {"sql": sql}, "INCOMPLETE", ["UNPROFILED_TABLE"])
    return cases


def freeze(cases: List[Case], out: Path) -> str:
    out.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(asdict(c), sort_keys=True) for c in cases]
    body = "\n".join(lines) + "\n"
    (out / "cases.jsonl").write_text(body)
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    (out / "manifest.sha256").write_text(f"{digest}  cases.jsonl\n")
    return digest


SYSTEMS: Dict[str, Dict[str, Any]] = {
    "forkproof": {"label": "FORKPROOF (all layers)", "profile_data": True, "disabled": set()},
    "no-data-reality": {"label": "Metadata-only ontology (no DuckDB profiles, no honesty gate)", "profile_data": False,
                        "disabled": {"G0_OPAQUE"}},
    "no-cfg-diff": {"label": "Without control-flow diffing", "profile_data": True, "disabled": {"G2_CFG"}},
    "no-model-checking": {"label": "Without interleaving search", "profile_data": True, "disabled": {"G3_RACE"}},
    "no-honesty-gate": {"label": "Without the observability gate", "profile_data": True, "disabled": {"G0_OPAQUE"}},
}


def _score(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    n = len(rows)
    passed = sum(r["passed"] for r in rows)
    risky = [r for r in rows if r["expect"] in {"BLOCK", "INCOMPLETE"}]
    false_safe = sum(r["got"] == "SAFE" for r in risky)
    safe = [r for r in rows if r["expect"] == "SAFE"]
    false_block = sum(r["got"] == "BLOCK" for r in safe)
    with_codes = [r for r in rows if r["expect_codes"]]
    code_hits = sum(set(r["expect_codes"]) <= set(r["codes"]) for r in with_codes)
    lat = sorted(r["ms"] for r in rows)
    return {
        "cases": n, "passed": passed, "pass_rate": round(passed / n, 4) if n else 0,
        "false_confidence_prevention": round(1 - false_safe / len(risky), 4) if risky else None,
        "false_safe": false_safe, "false_block_on_safe": false_block, "safe_cases": len(safe),
        "finding_code_recall": round(code_hits / len(with_codes), 4) if with_codes else None,
        "latency_ms_p50": round(statistics.median(lat), 1) if lat else None,
        "latency_ms_p99": round(lat[min(len(lat) - 1, int(0.99 * len(lat)))], 1) if lat else None,
    }


def run_benchmark(out: str = "forkproof_bench", cases: int = 150, seed: int = 20261111, systems: Optional[List[str]] = None,
                  verbose: bool = True) -> Dict[str, Any]:
    from .engine import Workspace

    outp = Path(out)
    suite = generate_cases(cases, seed)
    digest = freeze(suite, outp)
    root = D.build_demo(outp / "workspace")
    results: Dict[str, Any] = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "seed": seed,
                               "manifest_sha256": digest, "cases": len(suite),
                               "tracks": {t: sum(c.track == t for c in suite) for t in "ABCDF"},
                               "note": "Generated by the FORKPROOF authors from templates; a regression and ablation suite, "
                                       "not an independent benchmark.", "systems": {}, "by_track": {}}
    failures: List[str] = []
    for key in systems or list(SYSTEMS):
        cfg = SYSTEMS[key]
        ws = Workspace(root, profile_data=cfg["profile_data"], disabled_gates=cfg["disabled"],
                       pin_file=str(outp / f"pins-{key}.json"))
        rows = []
        for c in suite:
            t = time.perf_counter()
            try:
                v = ws.verify(c.proposal(), minimize_witness=False)
                got, codes = v.status, [f.code for f in v.findings]
            except Exception as exc:
                got, codes = "ERROR", [f"{type(exc).__name__}: {exc}"]
            ms = (time.perf_counter() - t) * 1000
            ok = got == c.expect and (not c.expect_codes or set(c.expect_codes) <= set(codes))
            rows.append({"id": c.id, "track": c.track, "bucket": c.bucket, "expect": c.expect, "got": got, "codes": codes,
                         "expect_codes": c.expect_codes, "passed": ok, "ms": ms})
            if key == "forkproof" and not ok:
                failures.append(f"| {c.id} | {c.bucket} | {c.expect} {c.expect_codes} | {got} {codes} |")
        ws.close()
        results["systems"][key] = {"label": cfg["label"], **_score(rows)}
        results["by_track"][key] = {t: _score([r for r in rows if r["track"] == t]) for t in "ABCDF"}
        (outp / f"rows-{key}.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        if verbose:
            s = results["systems"][key]
            print(f"{cfg['label']:<62} pass {s['passed']:>3}/{s['cases']}  false-safe {s['false_safe']:>3}  "
                  f"false-block {s['false_block_on_safe']:>2}/{s['safe_cases']}  p50 {s['latency_ms_p50']} ms")
    (outp / "RESULTS.json").write_text(json.dumps(results, indent=2))
    fail_md = ["# FORKPROOF benchmark failures", "",
               f"Suite sha256 `{digest}`, seed {seed}. Cases where the full system disagreed with the oracle.", "",
               "| case | bucket | expected | observed |", "| --- | --- | --- | --- |"] + (failures or ["| none | | | |"])
    (outp / "FAILURES.md").write_text("\n".join(fail_md) + "\n")
    return results
