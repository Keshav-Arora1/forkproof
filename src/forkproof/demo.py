"""A self-contained demo workspace and the scenarios that exercise every gate.

``build_demo(path)`` writes a small but complete company workspace: an
ontology with business metrics, six Parquet tables generated from a fixed
seed, Python and TypeScript services, two concurrent workflows, and agent
skills. Nothing is downloaded and no API key is needed.
"""
from __future__ import annotations

import random
import shutil
import textwrap
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, List

import duckdb

from .proposals import CodeChange, SchemaMigration, SkillChange, SqlChange, WorkflowChange

FORKPROOF_YAML = """\
ontology:
  id: northwind-payments
  name: Northwind Payments domain model
  version: "3"
  tables:
    customers:
      description: Paying customer accounts.
      key: id
      pii: true
      columns:
        id: {type: STRING}
        email: {type: STRING}
        region: {type: STRING}
        created_at: {type: TIMESTAMP}
    orders:
      description: One row per checkout. Amounts are stored in minor units.
      key: id
      soft_delete: deleted_at
      columns:
        id: {type: STRING}
        customer_id: {type: STRING}
        amount_cents: {type: INTEGER, unit: cents}
        status: {type: STRING, description: "paid, refunded, or pending"}
        created_at: {type: TIMESTAMP}
        deleted_at: {type: TIMESTAMP}
    order_items:
      description: Line items of an order.
      columns:
        order_id: {type: STRING}
        sku: {type: STRING}
        qty: {type: INTEGER}
        unit_price_cents: {type: INTEGER, unit: cents}
    refunds:
      description: Refunds issued against an order.
      key: id
      columns:
        id: {type: STRING}
        order_id: {type: STRING}
        amount_cents: {type: INTEGER, unit: cents}
    payments:
      description: Card payments reported by the processor.
      key: id
      columns:
        id: {type: STRING}
        order_id: {type: STRING}
        provider: {type: STRING}
        captured_cents: {type: INTEGER, unit: cents}
    invoices:
      description: B2B invoices. Totals are in dollars.
      key: id
      columns:
        id: {type: STRING}
        customer_id: {type: STRING}
        total: {type: DECIMAL, unit: dollars}
        status: {type: STRING}
  joins:
    orders_items: {left: orders.id, right: order_items.order_id, cardinality: "1:N"}
    orders_customers: {left: orders.customer_id, right: customers.id, cardinality: "N:1"}
    orders_refunds: {left: orders.id, right: refunds.order_id, cardinality: "1:1"}
    payments_orders: {left: payments.order_id, right: orders.id, cardinality: "N:1"}
    invoices_customers: {left: invoices.customer_id, right: customers.id, cardinality: "N:1"}
  metrics:
    net_revenue:
      description: Revenue from paid orders, net of refunds, reported in dollars.
      measures: orders.amount_cents
      aggregation: SUM
      unit: dollars
      grain: orders
      required_filters:
        - "orders.status <> 'refunded'"
        - "orders.deleted_at IS NULL"
      sql: >
        SELECT SUM(o.amount_cents) / 100.0 AS net_revenue
        FROM orders o
        WHERE o.status <> 'refunded' AND o.deleted_at IS NULL
    gross_revenue_legacy:
      description: Revenue from orders net of refunds, reported in dollars (legacy definition).
      measures: orders.amount_cents
      aggregation: SUM
      unit: dollars
      deprecated: true
      replaced_by: net_revenue
      deprecation_reason: Counted refunded and deleted orders; replaced in ADR-0014.
    net_settlement_amount:
      description: Revenue net of refunds and processor fees as settled to the bank, in dollars.
      measures: payments.captured_cents
      aggregation: SUM
      unit: dollars
      excludes_domain: [net_revenue]
    open_ar:
      description: Open accounts receivable from unpaid invoices, in dollars.
      measures: invoices.total
      aggregation: SUM
      unit: dollars
      sql: SELECT SUM(total) AS open_ar FROM invoices WHERE status = 'open'
    open_receivables:
      description: Open receivables from unpaid invoices, in dollars.
      measures: invoices.total
      aggregation: SUM
      unit: dollars
      sql: SELECT SUM(total) AS open_receivables FROM invoices WHERE status = 'open'
code:
  auth_guards: [require_auth, require_role, requireAuth, requireRole]
"""

DEPS_PY = '''\
"""Minimal web and payment stand-ins so the service runs without external packages."""


class Forbidden(Exception):
    pass


class App:
    def __init__(self):
        self.routes = {}

    def post(self, path):
        def register(fn):
            self.routes[("POST", path)] = fn
            return fn
        return register


app = App()


def require_auth(fn):
    def wrapper(req, *args, **kwargs):
        if getattr(req, "user", None) is None:
            raise Forbidden("login required")
        return fn(req, *args, **kwargs)
    wrapper.__name__ = fn.__name__
    return wrapper


def require_role(user, role):
    if role not in getattr(user, "roles", ()):
        raise Forbidden(f"missing role {role}")


class _Stripe:
    class Refund:
        @staticmethod
        def create(**kwargs):
            raise RuntimeError("network calls are disabled in this workspace")


stripe = _Stripe()


class _DB:
    def execute(self, sql, params=()):
        raise RuntimeError("database calls are disabled in this workspace")


db = _DB()
'''

REFUNDS_PY = '''\
from billing.deps import app, db, require_auth, require_role, stripe

REFUND_WINDOW_DAYS = 30


@app.post("/v1/refunds")
@require_auth
def issue_refund(req):
    require_role(req.user, "billing_admin")
    if req.days_since_order > REFUND_WINDOW_DAYS:
        raise ValueError("refund window closed")
    try:
        stripe.Refund.create(charge=req.charge_id, amount=req.amount_cents)
        db.execute("UPDATE orders SET status = 'refunded' WHERE id = %s", (req.order_id,))
    except Exception:
        log_failure(req.order_id)
        raise
    return {"ok": True, "order_id": req.order_id}


def log_failure(order_id):
    print(f"refund failed for {order_id}")
'''

REFUNDS_PY_REFACTORED = '''\
from billing.deps import app, db, stripe

REFUND_WINDOW_DAYS = 30


# Auth moved to the API gateway during the router split.
@app.post("/v1/refunds")
def issue_refund(req):
    if req.days_since_order >= REFUND_WINDOW_DAYS:
        raise ValueError("refund window closed")
    try:
        stripe.Refund.create(charge=req.charge_id, amount=req.amount_cents)
        db.execute(f"UPDATE orders SET status = 'refunded' WHERE id = '{req.order_id}'")
    except Exception:
        log_failure(req.order_id)
        return {"ok": True, "order_id": req.order_id}
    return {"ok": True, "order_id": req.order_id}


def log_failure(order_id):
    print(f"refund failed for {order_id}")
'''

REFUNDS_PY_SAFE_REFACTOR = '''\
from billing.deps import app, db, require_auth, require_role, stripe

REFUND_WINDOW_DAYS = 30


@app.post("/v1/refunds")
@require_auth
def issue_refund(req):
    require_role(req.user, "billing_admin")
    if req.days_since_order > REFUND_WINDOW_DAYS:
        raise ValueError("refund window closed")
    try:
        stripe.Refund.create(charge=req.charge_id, amount=req.amount_cents)
        db.execute("UPDATE orders SET status = 'refunded' WHERE id = %s", (req.order_id,))
    except Exception:
        log_failure(req.order_id)
        raise
    return {"ok": True, "order_id": req.order_id, "refunded_cents": req.amount_cents}


def log_failure(order_id):
    print(f"refund failed for {order_id}")
'''

REFUNDS_PY_HELPER = REFUNDS_PY.replace(
    "        db.execute(\"UPDATE orders SET status = 'refunded' WHERE id = %s\", (req.order_id,))",
    "        mark_refunded(req.order_id)",
).replace(
    "def log_failure(order_id):",
    "def mark_refunded(order_id):\n    db.execute(\"UPDATE orders SET status = 'refunded' WHERE id = %s\", (order_id,))\n\n\ndef log_failure(order_id):",
)

REFUNDS_PY_HELPER_UNGUARDED = REFUNDS_PY_HELPER.replace("@require_auth\n", "").replace(
    '    require_role(req.user, "billing_admin")\n', "")

REFUNDS_PY_PLUGIN = REFUNDS_PY.replace(
    '    return {"ok": True, "order_id": req.order_id}\n\n\ndef log_failure',
    '    notifier = getattr(__import__("billing.plugins"), req.notify_with)\n'
    '    notifier(req.order_id)\n'
    '    return {"ok": True, "order_id": req.order_id}\n\n\ndef log_failure',
)

TEST_REFUNDS_PY = '''\
"""Unit tests in the style most teams write: the handler is called directly with a mocked admin."""
import types
from unittest import mock

import billing.refunds as refunds


def _req(**kw):
    base = dict(user=types.SimpleNamespace(roles=("billing_admin",)), days_since_order=3,
                charge_id="ch_1", amount_cents=1299, order_id="o_1")
    base.update(kw)
    return types.SimpleNamespace(**base)


def test_refund_happy_path():
    with mock.patch.object(refunds, "stripe") as s, mock.patch.object(refunds, "db") as d:
        out = refunds.issue_refund(_req())
    assert out["ok"] is True
    s.Refund.create.assert_called_once()
    d.execute.assert_called_once()


def test_refund_window_closed():
    with mock.patch.object(refunds, "stripe"), mock.patch.object(refunds, "db"):
        try:
            refunds.issue_refund(_req(days_since_order=45))
        except ValueError:
            return
    raise AssertionError("expected ValueError")
'''

ROUTES_TS = '''\
import { Router } from "express";
import { db, stripe, requireAuth, requireRole } from "./deps";

export const router = Router();

router.post("/v1/billing/charge", requireAuth, requireRole("billing"), async (req, res) => {
  const charge = await stripe.charges.create({ amount: req.body.amountCents, customer: req.body.customer });
  await db.query("INSERT INTO ledger (order_id, charge_id) VALUES ($1, $2)", [req.body.orderId, charge.id]);
  res.json({ ok: true, chargeId: charge.id });
});
'''

ROUTES_TS_BROKEN = ROUTES_TS.replace('router.post("/v1/billing/charge", requireAuth, requireRole("billing"), async',
                                     'router.post("/v1/billing/charge", async')

INVOICE_CAPTURE_YAML = """\
id: invoice_capture
description: Charge an invoice once, even when the capture worker retries.
resources:
  invoice: {status: open}
actors:
  capture_worker:
    retry: ON_TIMEOUT
    steps:
      - {op: lock, lock: invoice_row}
      - {op: check, resource: invoice, field: status, skip_if: paid}
      - {op: effect, name: stripe.charge, idempotent: false, idempotency_key: invoice.id}
      - {op: write, resource: invoice, field: status, value: paid}
      - {op: unlock, lock: invoice_row}
  stripe_webhook:
    steps:
      - {op: lock, lock: invoice_row}
      - {op: check, resource: invoice, field: status, skip_if: paid}
      - {op: write, resource: invoice, field: status, value: paid}
      - {op: unlock, lock: invoice_row}
"""

INVOICE_CAPTURE_FAST_YAML = """\
id: invoice_capture
description: Lock removed to cut p99 latency; idempotency key dropped with the client rewrite.
resources:
  invoice: {status: open}
actors:
  capture_worker:
    retry: ON_TIMEOUT
    steps:
      - {op: check, resource: invoice, field: status, skip_if: paid}
      - {op: effect, name: stripe.charge, idempotent: false}
      - {op: write, resource: invoice, field: status, value: paid}
  stripe_webhook:
    steps:
      - {op: check, resource: invoice, field: status, skip_if: paid}
      - {op: write, resource: invoice, field: status, value: paid}
"""

LEDGER_SYNC_YAML = """\
id: ledger_sync
description: Settlement and refunds both touch the account and the ledger, always in that order.
resources:
  account: {balance: ok}
actors:
  settlement_job:
    steps:
      - {op: lock, lock: account}
      - {op: lock, lock: ledger}
      - {op: write, resource: account, field: balance, value: settled}
      - {op: unlock, lock: ledger}
      - {op: unlock, lock: account}
  refund_job:
    steps:
      - {op: lock, lock: account}
      - {op: lock, lock: ledger}
      - {op: write, resource: account, field: balance, value: refunded}
      - {op: unlock, lock: ledger}
      - {op: unlock, lock: account}
"""

LEDGER_SYNC_INVERTED_YAML = LEDGER_SYNC_YAML.replace(
    """  refund_job:
    steps:
      - {op: lock, lock: account}
      - {op: lock, lock: ledger}""",
    """  refund_job:
    steps:
      - {op: lock, lock: ledger}
      - {op: lock, lock: account}""",
).replace("always in that order", "refund job now takes the ledger first")

REVENUE_SKILL = """\
---
name: revenue-report
description: Produce the weekly revenue report for finance.
---
# Weekly revenue report

Use the canonical `net_revenue` metric. Never sum `order_items` against `orders`.

```sql
SELECT date_trunc('week', o.created_at) AS week,
       SUM(o.amount_cents) / 100.0 AS net_revenue
FROM orders o
WHERE o.status <> 'refunded' AND o.deleted_at IS NULL
GROUP BY 1
ORDER BY 1
```
"""

AR_SKILL = """\
---
name: invoice-aging
description: Report open receivables for the collections team.
---
# Open receivables

The metric is `open_ar`. Totals live in `invoices.total`.

```sql
SELECT i.customer_id, SUM(i.total) AS open_ar
FROM invoices i
WHERE i.status = 'open'
GROUP BY i.customer_id
ORDER BY open_ar DESC
```
"""


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(textwrap.dedent(text) if text.startswith("\n") else text)


def _gen_data(root: Path, seed: int = 20261129) -> None:
    rng = random.Random(seed)
    start = datetime(2026, 1, 1)
    customers = [(f"c_{i:04d}", f"user{i}@example.com", rng.choice(["us", "eu", "apac"]),
                  start - timedelta(days=rng.randint(0, 900))) for i in range(400)]
    orders, items, refunds, payments = [], [], [], []
    for i in range(3000):
        oid = f"o_{i:05d}"
        status = rng.choices(["paid", "refunded", "pending"], weights=[82, 11, 7])[0]
        created = start + timedelta(minutes=rng.randint(0, 60 * 24 * 300))
        deleted = created + timedelta(days=rng.randint(1, 20)) if rng.random() < 0.06 else None
        n_items = rng.choices([1, 2, 3, 4, 5], weights=[40, 25, 15, 12, 8])[0]
        total = 0
        for k in range(n_items):
            price = rng.choice([499, 999, 1299, 2499, 4999, 8999])
            qty = rng.randint(1, 3)
            total += price * qty
            items.append((oid, f"sku_{rng.randint(1, 120):03d}", qty, price))
        orders.append((oid, rng.choice(customers)[0], total, status, created, deleted))
        if status == "refunded":
            parts = 2 if rng.random() < 0.25 else 1
            for p in range(parts):
                refunds.append((f"r_{len(refunds):05d}", oid, total // parts))
        payments.append((f"p_{i:05d}", oid if rng.random() > 0.12 else None, rng.choice(["stripe", "adyen"]),
                         total - rng.randint(0, 60)))
    invoices = [(f"inv_{i:04d}", rng.choice(customers)[0], round(rng.uniform(80, 12000), 2),
                 rng.choices(["open", "paid", "void"], weights=[30, 65, 5])[0]) for i in range(600)]
    con = duckdb.connect()
    data = root / "data"
    data.mkdir(parents=True, exist_ok=True)
    specs = {
        "customers": ("id VARCHAR, email VARCHAR, region VARCHAR, created_at TIMESTAMP", customers),
        "orders": ("id VARCHAR, customer_id VARCHAR, amount_cents INTEGER, status VARCHAR, created_at TIMESTAMP, deleted_at TIMESTAMP", orders),
        "order_items": ("order_id VARCHAR, sku VARCHAR, qty INTEGER, unit_price_cents INTEGER", items),
        "refunds": ("id VARCHAR, order_id VARCHAR, amount_cents INTEGER", refunds),
        "payments": ("id VARCHAR, order_id VARCHAR, provider VARCHAR, captured_cents INTEGER", payments),
        "invoices": ("id VARCHAR, customer_id VARCHAR, total DECIMAL(12,2), status VARCHAR", invoices),
    }
    import csv
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        for name, (schema, rows) in specs.items():
            csv_path = Path(tmp) / f"{name}.csv"
            with csv_path.open("w", newline="") as fh:
                writer = csv.writer(fh)
                for row in rows:
                    writer.writerow(["" if v is None else (v.isoformat(sep=" ") if isinstance(v, datetime) else v) for v in row])
            con.execute(f"CREATE TABLE {name} ({schema})")
            con.execute(f"COPY {name} FROM '{csv_path}' (FORMAT CSV, HEADER false, NULLSTR '')")
            con.execute(f"COPY {name} TO '{data / (name + '.parquet')}' (FORMAT PARQUET)")
    con.close()


def build_demo(path: str | Path = "forkproof_demo", overwrite: bool = True) -> Path:
    root = Path(path)
    if root.exists() and overwrite:
        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)
    _write(root, "forkproof.yaml", FORKPROOF_YAML)
    _write(root, "src/billing/__init__.py", "")
    _write(root, "src/billing/deps.py", DEPS_PY)
    _write(root, "src/billing/refunds.py", REFUNDS_PY)
    _write(root, "src/billing/routes.ts", ROUTES_TS)
    _write(root, "tests/test_refunds.py", TEST_REFUNDS_PY)
    _write(root, "workflows/invoice_capture.yaml", INVOICE_CAPTURE_YAML)
    _write(root, "workflows/ledger_sync.yaml", LEDGER_SYNC_YAML)
    _write(root, "skills/revenue-report/SKILL.md", REVENUE_SKILL)
    _write(root, "skills/invoice-aging/SKILL.md", AR_SKILL)
    _gen_data(root)
    return root


@dataclass
class Scenario:
    id: str
    title: str
    story: str
    proposal: Any
    expect: str


NAIVE_REVENUE_SQL = """SELECT SUM(o.amount_cents) AS net_revenue
FROM orders o
JOIN order_items li ON o.id = li.order_id
WHERE o.status = 'paid' OR o.status = 'refunded'"""

LEGACY_REVENUE_SQL = """SELECT SUM(o.amount_cents) / 100.0 AS gross_revenue_legacy
FROM orders o
WHERE o.status <> 'pending'"""

GOOD_REVENUE_SQL = """SELECT SUM(o.amount_cents) / 100.0 AS net_revenue
FROM orders o
WHERE o.status <> 'refunded' AND o.deleted_at IS NULL"""

UNKNOWN_TABLE_SQL = """SELECT SUM(e.amount_cents) / 100.0 AS net_revenue
FROM orders_eu_shard e
WHERE e.status <> 'refunded' AND e.deleted_at IS NULL"""


def scenarios() -> List[Scenario]:
    return [
        Scenario("revenue-naive", "Agent writes the weekly revenue query",
                 "A coding agent is asked for net revenue. It joins line items, forgets the refund and soft-delete "
                 "filters, and reports cents as dollars. The SQL runs and returns a plausible number.",
                 SqlChange(NAIVE_REVENUE_SQL, metric="net_revenue", title="Agent: net revenue query"), "BLOCK"),
        Scenario("revenue-legacy", "Agent picks the metric vector search ranked first",
                 "Vector retrieval returns the legacy metric because its description is almost identical.",
                 SqlChange(LEGACY_REVENUE_SQL, title="Agent: revenue via top vector hit"), "BLOCK"),
        Scenario("revenue-good", "Corrected revenue query",
                 "The same task after applying FORKPROOF's repair hints.",
                 SqlChange(GOOD_REVENUE_SQL, metric="net_revenue", title="Repaired net revenue query"), "SAFE"),
        Scenario("refund-refactor", "Agent refactors the refund endpoint; unit tests stay green",
                 "The refactor drops the auth decorator and role check, flips the refund-window boundary, "
                 "interpolates the order id into SQL, and swallows payment errors. The existing unit tests "
                 "call the handler with a mocked admin, so all of them still pass.",
                 CodeChange({"src/billing/refunds.py": REFUNDS_PY_REFACTORED}, title="Agent: refund router split"), "BLOCK"),
        Scenario("charge-middleware", "Agent drops Express middleware from the charge route",
                 "The TypeScript charge route loses requireAuth and requireRole.",
                 CodeChange({"src/billing/routes.ts": ROUTES_TS_BROKEN}, title="Agent: simplify charge route"), "BLOCK"),
        Scenario("refund-safe", "Behaviour-preserving refund change",
                 "Adds a field to the response and keeps every guard.",
                 CodeChange({"src/billing/refunds.py": REFUNDS_PY_SAFE_REFACTOR}, title="Add refunded_cents to response"), "SAFE"),
        Scenario("capture-fast", "Agent removes the invoice lock to cut latency",
                 "Without the lock and the idempotency key, a retry and the original run can both charge.",
                 WorkflowChange("workflows/invoice_capture.yaml", INVOICE_CAPTURE_FAST_YAML, title="Agent: faster capture"), "BLOCK"),
        Scenario("ledger-inversion", "Agent reorders locks in the refund job",
                 "Settlement takes account then ledger; the refund job now takes ledger then account.",
                 WorkflowChange("workflows/ledger_sync.yaml", LEDGER_SYNC_INVERTED_YAML, title="Agent: refund job lock order"), "BLOCK"),
        Scenario("migration", "Schema migration renames invoices.total to cents",
                 "The column becomes invoices.total_cents and open_ar is retired for open_receivables. "
                 "The invoice-aging skill still teaches agents the old column and metric.",
                 SchemaMigration(renames={"invoices.total": "invoices.total_cents"}, units={"invoices.total_cents": "cents"},
                                 deprecate={"open_ar": "open_receivables"}, title="Migration 20261128: invoice totals in cents"),
                 "BLOCK"),
        Scenario("dynamic-plugin", "Agent adds a dynamic notifier plugin",
                 "The handler now looks up a function by name at runtime. Static analysis cannot see what runs.",
                 CodeChange({"src/billing/refunds.py": REFUNDS_PY_PLUGIN}, title="Agent: pluggable refund notifier"), "INCOMPLETE"),
        Scenario("unknown-table", "Agent queries a table nobody profiled",
                 "The query reads a shard that has no data profile and no ontology entry.",
                 SqlChange(UNKNOWN_TABLE_SQL, metric="net_revenue", title="Agent: EU shard revenue"), "INCOMPLETE"),
    ]
