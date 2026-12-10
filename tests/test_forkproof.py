"""Regression, invariant, and protocol tests for FORKPROOF."""
from __future__ import annotations

import json
import urllib.error
from io import BytesIO
from unittest.mock import patch

import pytest

from forkproof.agents import verify_and_repair
from forkproof.demo import (
    INVOICE_CAPTURE_FAST_YAML,
    LEDGER_SYNC_INVERTED_YAML,
    REFUNDS_PY_REFACTORED,
    build_demo,
    scenarios,
)
from forkproof.engine import Workspace
from forkproof.explorer import explore_workflow, load_model
from forkproof.gates import GateContext
from forkproof.mcp import Server
from forkproof.proposals import CodeChange, SqlChange, WorkflowChange
from forkproof.providers import ProviderError, Router, build_providers


@pytest.fixture(scope="module")
def demo_ws(tmp_path_factory):
    root = build_demo(tmp_path_factory.mktemp("northwind"))
    ws = Workspace(root)
    yield ws
    ws.close() if hasattr(ws, "close") else ws.graph.close()


def test_demo_scenarios_and_canonical_immutability(demo_ws: Workspace):
    before = demo_ws.snapshot()
    before_sig = (len(before.nodes), len(before.rels), sorted(n["uid"] for n in before.nodes))
    for sc in scenarios():
        v = demo_ws.verify(sc.proposal)
        assert v.status == sc.expect, f"{sc.title}: got {v.status}, expected {sc.expect}"
        assert v.fork["canonical_unchanged"] is True
        if v.witness:
            assert v.witness.lossless is True
    after = demo_ws.snapshot()
    after_sig = (len(after.nodes), len(after.rels), sorted(n["uid"] for n in after.nodes))
    assert before_sig == after_sig


def test_quickxplain_handles_zero_edge_and_invalid_sql(demo_ws: Workspace):
    # Regression test: zero-edge witnesses (e.g. SQL_PARSE_ERROR) must not recurse infinitely.
    v_bad = demo_ws.verify(SqlChange("SELECT INVALID SQL (((", metric="net_revenue"))
    assert v_bad.status == "BLOCK"
    assert [f.code for f in v_bad.findings] == ["SQL_PARSE_ERROR"]
    assert v_bad.witness is not None and len(v_bad.witness.nodes) == 1

    v_grain = demo_ws.verify(SqlChange("SELECT 1 AS net_revenue", metric="net_revenue"))
    assert v_grain.status == "WARN"
    assert [f.code for f in v_grain.findings] == ["METRIC_GRAIN_MISMATCH"]


def test_rule_repair_fixes_sql_and_workflow(demo_ws: Workspace):
    bad_sql = SqlChange(
        "SELECT SUM(o.amount_cents) AS net_revenue FROM orders o JOIN order_items oi ON oi.order_id = o.id",
        metric="net_revenue",
    )
    steps = verify_and_repair(demo_ws, bad_sql, max_rounds=4)
    assert steps[0].verdict.status == "BLOCK"
    assert steps[-1].verdict.status == "SAFE"

    bad_wf = WorkflowChange("workflows/invoice_capture.yaml", INVOICE_CAPTURE_FAST_YAML)
    wf_steps = verify_and_repair(demo_ws, bad_wf, max_rounds=3)
    assert wf_steps[0].verdict.status == "BLOCK"
    assert wf_steps[-1].verdict.status == "SAFE"


def test_symmetry_reduction_matches_unreduced_search(demo_ws: Workspace):
    for yaml_text, expect_violation in [
        (INVOICE_CAPTURE_FAST_YAML, "DOUBLE_EFFECT"),
        (LEDGER_SYNC_INVERTED_YAML, "DEADLOCK"),
    ]:
        snap = demo_ws.snapshot()
        fork = demo_ws.graph.fork("sym-check", snap)
        try:
            demo_ws._apply(fork, WorkflowChange("workflows/test.yaml", yaml_text), GateContext(), {})
            wf_id = "invoice_capture" if "invoice_capture" in yaml_text else "ledger_sync"
            model = load_model(fork, wf_id, "proposed")
            red = explore_workflow(model, symmetry=True)
            raw = explore_workflow(model, symmetry=False)
            assert [v["kind"] for v in red["violations"]] == [expect_violation]
            assert [v["kind"] for v in raw["violations"]] == [expect_violation]
            assert red["explored"] <= raw["explored"]
        finally:
            fork.close()


def test_mcp_server_all_tools(demo_ws: Workspace):
    srv = Server(demo_ws)
    init = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init["result"]["protocolVersion"] == "2025-06-18"

    tools = srv.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    assert len(tools["result"]["tools"]) == 7

    res_schema = srv.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                             "params": {"name": "forkproof_schema", "arguments": {}}})
    assert "net_revenue" in res_schema["result"]["structuredContent"]["metrics"]

    res_code = srv.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                           "params": {"name": "forkproof_verify_code",
                                      "arguments": {"files": {"src/billing/refunds.py": REFUNDS_PY_REFACTORED}}}})
    assert res_code["result"]["structuredContent"]["status"] == "BLOCK"

    res_wf = srv.handle({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                         "params": {"name": "forkproof_verify_workflow",
                                    "arguments": {"path": "workflows/invoice_capture.yaml",
                                                  "text": INVOICE_CAPTURE_FAST_YAML}}})
    assert res_wf["result"]["structuredContent"]["status"] == "BLOCK"

    res_mig = srv.handle({"jsonrpc": "2.0", "id": 6, "method": "tools/call",
                          "params": {"name": "forkproof_verify_migration",
                                     "arguments": {"renames": {"invoices.total": "invoices.total_cents"},
                                                   "deprecate": {"open_ar": "open_receivables"}}}})
    assert res_mig["result"]["structuredContent"]["status"] == "BLOCK"
    assert res_mig["result"]["structuredContent"]["skill_repairs"][0]["status"] == "REPAIRED"

    res_metric = srv.handle({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                             "params": {"name": "forkproof_find_metric",
                                        "arguments": {"text": "gross revenue", "k": 3}}})
    hits = res_metric["result"]["structuredContent"]["hits"]
    assert any(h["verdict"] == "VECTOR_ILLUSION_DEPRECATED" for h in hits)

    bad = srv.handle({"jsonrpc": "2.0", "id": 8, "method": "tools/call",
                      "params": {"name": "missing_tool", "arguments": {}}})
    assert bad["error"]["code"] == -32602


def test_router_rate_limits_and_daily_quota(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "dummy-groq")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "dummy-cf")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "dummy-acct")
    provs = build_providers()
    assert provs["groq"].limits.concurrency == 1
    assert provs["groq"].limits.tpm == 5000

    router = Router(provs)
    err = urllib.error.HTTPError(
        "https://api.cloudflare.com/x",
        429,
        "Too Many Requests",
        hdrs={},
        fp=BytesIO(b'{"errors":[{"message":"you have used up your daily free allocation of 10,000 neurons"}]}'),
    )
    with patch("urllib.request.urlopen", side_effect=err):
        with pytest.raises(ProviderError) as exc_info:
            router.chat("cloudflare", "@cf/meta/llama-3.3-70b-instruct-fp8-fast", [{"role": "user", "content": "hi"}])
    assert exc_info.value.retryable is False
    assert provs["cloudflare"].available() is False
